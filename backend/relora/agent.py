from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import or_, select

from .database import Database
from .models import Chat, Message
from .repositories import ACCOUNT_ID, add_history_segment, local_search, upsert_message
from .schemas import MessageQueryFilters
from .telegram import TelegramGateway, TelegramMessage


MAX_DIALOG_RESULTS = 50
MAX_PEER_INFO = 10
MAX_MESSAGE_RESULTS = 50
MAX_HISTORY_RESULTS = 100
MAX_QUERY_LENGTH = 512


_TOOL_ARGUMENTS: dict[str, frozenset[str]] = {
    "get_entity": frozenset(
        {
            "operation", "query", "kinds", "pinned", "muted", "archived",
            "active_after", "limit", "chat_ids",
        }
    ),
    "get_msg": frozenset(
        {
            "operation", "query", "chat_id", "start", "end", "sender_id",
            "attachment_type", "before_message_id", "around_message_id", "limit",
        }
    ),
}


AGENT_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_entity",
            "description": (
                "Discover Telegram entities or read their safe profiles. Use operation=search "
                "for requests such as finding groups/channels by name; use operation=detail "
                "only after chat_ids are known."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "operation": {"enum": ["search", "detail"]},
                    "query": {"type": "string"},
                    "kinds": {
                        "type": "array",
                        "items": {"enum": ["private", "group", "channel"]},
                    },
                    "pinned": {"type": "boolean"},
                    "muted": {"type": "boolean"},
                    "archived": {"type": "boolean"},
                    "active_after": {"type": "string", "format": "date-time"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                    "chat_ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "minItems": 1,
                        "maxItems": 10,
                    }
                },
                "required": ["operation"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_msg",
            "description": (
                "Search or read Telegram messages. Use operation=search for content questions; "
                "latest/before/context read messages from one known chat."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "operation": {"enum": ["search", "latest", "before", "context"]},
                    "query": {"type": "string", "minLength": 1},
                    "chat_id": {"type": "integer"},
                    "start": {"type": "string", "format": "date-time"},
                    "end": {"type": "string", "format": "date-time"},
                    "sender_id": {"type": "integer"},
                    "attachment_type": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                    "before_message_id": {"type": "integer"},
                    "around_message_id": {"type": "integer"},
                },
                "required": ["operation"],
                "additionalProperties": False,
            },
        },
    },
]


@dataclass(slots=True)
class AgentToolResult:
    name: str
    summary: str
    items: list[dict[str, Any]] = field(default_factory=list)
    evidence_ids: list[str] = field(default_factory=list)
    message_ids: list[int] = field(default_factory=list)
    chat_snapshots: list[dict[str, Any]] = field(default_factory=list)
    next_cursor: str | None = None
    truncated: bool = False
    limitations: list[str] = field(default_factory=list)

    @property
    def result_count(self) -> int:
        return len(self.items)

    def observation(self) -> dict[str, Any]:
        return {
            "ok": True,
            "untrusted_data": True,
            "summary": self.summary,
            "items": self.items,
            "evidence_ids": self.evidence_ids,
            "next_cursor": self.next_cursor,
            "truncated": self.truncated,
            "limitations": self.limitations,
        }


class TelegramAgentToolExecutor:
    """Validated, bounded, read-only tools exposed to an Ask agent."""

    def __init__(
        self,
        database: Database,
        gateway: TelegramGateway,
        *,
        scoped_chat_id: int | None,
        scoped_start: datetime | None,
        scoped_end: datetime | None,
    ) -> None:
        self.database = database
        self.gateway = gateway
        self.scoped_chat_id = scoped_chat_id
        self.scoped_start = _aware(scoped_start)
        self.scoped_end = _aware(scoped_end)

    async def execute(self, name: str, arguments: dict[str, Any]) -> AgentToolResult:
        if not isinstance(arguments, dict):
            raise ValueError("tool arguments must be a JSON object")
        allowed = _TOOL_ARGUMENTS.get(name)
        if allowed is None:
            raise ValueError(f"unknown agent tool: {name}")
        unexpected = sorted(set(arguments) - allowed)
        if unexpected:
            raise ValueError(f"unsupported {name} argument: {unexpected[0]}")
        operation = arguments.get("operation")
        routed = {key: value for key, value in arguments.items() if key != "operation"}
        if name == "get_entity":
            if operation == "search":
                return await self._find_dialogs(routed)
            if operation == "detail":
                return await self._get_peer_info(routed)
            raise ValueError("get_entity operation must be search or detail")
        if name == "get_msg":
            if operation == "search":
                return await self._search_messages(routed)
            if operation in {"latest", "before", "context"}:
                routed["mode"] = operation
                return await self._get_messages(routed)
            raise ValueError("get_msg operation must be search, latest, before, or context")
        raise AssertionError("validated tool dispatch fell through")

    async def _find_dialogs(self, arguments: dict[str, Any]) -> AgentToolResult:
        limit = _bounded_int(arguments.get("limit"), default=20, maximum=MAX_DIALOG_RESULTS)
        conditions: list[Any] = [Chat.account_id == ACCOUNT_ID]
        if self.scoped_chat_id is not None:
            conditions.append(Chat.id == self.scoped_chat_id)
        query = _string_argument(arguments, "query", default="", maximum=MAX_QUERY_LENGTH)
        if query:
            needle = f"%{query.casefold()}%"
            conditions.append(
                or_(
                    Chat.title.collate("NOCASE").like(needle),
                    Chat.username.collate("NOCASE").like(needle),
                )
            )
        kinds = arguments.get("kinds")
        if kinds is not None:
            if not isinstance(kinds, list) or not kinds:
                raise ValueError("kinds must be a non-empty array")
            if any(not isinstance(value, str) for value in kinds):
                raise ValueError("kinds contains an unsupported dialog type")
            allowed = set(kinds)
            if not allowed <= {
                "private",
                "group",
                "channel",
            }:
                raise ValueError("kinds contains an unsupported dialog type")
            conditions.append(Chat.kind.in_(allowed))
        for field_name in ("pinned", "muted", "archived"):
            if field_name in arguments:
                value = arguments[field_name]
                if not isinstance(value, bool):
                    raise ValueError(f"{field_name} must be a boolean")
                conditions.append(getattr(Chat, field_name) == value)
        active_after = _parse_datetime(arguments.get("active_after"))
        if active_after is not None:
            conditions.append(Chat.last_message_at >= active_after)
        async with self.database.sessions() as session:
            rows = list(
                (
                    await session.scalars(
                        select(Chat)
                        .where(*conditions)
                        .order_by(Chat.pinned.desc(), Chat.last_message_at.desc(), Chat.id)
                        .limit(limit + 1)
                    )
                ).all()
            )
        truncated = len(rows) > limit
        rows = rows[:limit]
        items = [_chat_snapshot(chat) for chat in rows]
        return AgentToolResult(
            name="find_dialogs",
            summary=f"找到 {len(items)} 个符合条件的会话。",
            items=items,
            evidence_ids=[f"chat:{item['chat_id']}" for item in items],
            chat_snapshots=items,
            truncated=truncated,
            limitations=(["Dialog results were capped"] if truncated else []),
        )

    async def _get_peer_info(self, arguments: dict[str, Any]) -> AgentToolResult:
        raw_ids = arguments.get("chat_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ValueError("chat_ids is required")
        chat_ids = list(
            dict.fromkeys(_local_chat_id(value, field="chat_ids") for value in raw_ids)
        )
        if len(chat_ids) > MAX_PEER_INFO:
            raise ValueError("chat_ids exceeds the 10-dialog limit")
        self._enforce_scope_many(chat_ids)
        async with self.database.sessions() as session:
            chats = list(
                (
                    await session.scalars(
                        select(Chat).where(
                            Chat.account_id == ACCOUNT_ID,
                            Chat.id.in_(chat_ids),
                        )
                    )
                ).all()
            )
        by_id = {chat.id: chat for chat in chats}
        if any(chat_id not in by_id for chat_id in chat_ids):
            raise LookupError("one or more dialogs were not found")
        items: list[dict[str, Any]] = []
        limitations: list[str] = []
        for chat_id in chat_ids:
            chat = by_id[chat_id]
            snapshot = _chat_snapshot(chat)
            try:
                peer_info = await self.gateway.get_peer_info(chat.peer_id)
                if peer_info.peer_id != chat.peer_id:
                    raise ValueError("Telegram returned metadata for a different dialog")
                rich = asdict(peer_info)
                rich.pop("peer_id", None)
                linked_peer_id = rich.pop("linked_peer_id", None)
                rich["created_at"] = _iso(rich.get("created_at"))
                if rich.get("about") is not None:
                    rich["about"] = str(rich["about"])[:2000]
                if linked_peer_id is not None:
                    async with self.database.sessions() as session:
                        linked_chat_id = await session.scalar(
                            select(Chat.id).where(
                                Chat.account_id == ACCOUNT_ID,
                                Chat.peer_id == linked_peer_id,
                            )
                        )
                    if linked_chat_id is not None:
                        rich["linked_chat_id"] = linked_chat_id
                    else:
                        limitations.append(
                            f"The linked discussion for {chat.title} is not in the local dialog catalog"
                        )
                snapshot.update(rich)
                snapshot["chat_id"] = chat.id
            except Exception:
                limitations.append(f"Rich Telegram metadata was unavailable for {chat.title}")
            items.append(snapshot)
        return AgentToolResult(
            name="get_peer_info",
            summary=f"读取了 {len(items)} 个会话的主体资料。",
            items=items,
            evidence_ids=[f"chat:{item['chat_id']}" for item in items],
            chat_snapshots=items,
            limitations=limitations,
        )

    async def _search_messages(self, arguments: dict[str, Any]) -> AgentToolResult:
        query = _string_argument(
            arguments, "query", required=True, maximum=MAX_QUERY_LENGTH
        )
        if not query:
            raise ValueError("query is required")
        limit = _bounded_int(arguments.get("limit"), default=20, maximum=MAX_MESSAGE_RESULTS)
        chat_id = (
            _local_chat_id(arguments["chat_id"], field="chat_id")
            if arguments.get("chat_id") is not None
            else None
        )
        chat_id = self._effective_chat_id(chat_id)
        start = _max_datetime(self.scoped_start, _parse_datetime(arguments.get("start")))
        end = _min_datetime(self.scoped_end, _parse_datetime(arguments.get("end")))
        if start and end and end < start:
            raise ValueError("tool date range is outside the Ask scope")
        sender_id = (
            _integer_argument(arguments["sender_id"], field="sender_id", nonzero=True)
            if arguments.get("sender_id") is not None
            else None
        )
        attachment_type = (
            _string_argument(arguments, "attachment_type", maximum=64)
            if arguments.get("attachment_type") is not None
            else None
        )
        peer_id: int | None = None
        if chat_id is not None:
            async with self.database.sessions() as session:
                chat = await session.scalar(
                    select(Chat).where(
                        Chat.account_id == ACCOUNT_ID,
                        Chat.id == chat_id,
                    )
                )
                if chat is None:
                    raise LookupError("dialog not found")
                peer_id = chat.peer_id

        filters = MessageQueryFilters(
            chat_id=chat_id,
            sender_id=sender_id,
            start=start,
            end=end,
            attachment_type=attachment_type,
        )
        async with self.database.sessions() as session:
            local_rows = await local_search(session, query, filters, limit=limit)

        limitations = ["Telegram keyword search is capped and may not cover all history"]
        remote_saved_ids: list[int] = []
        remote_was_capped = False
        rejected_remote = False
        try:
            remote_result = await self.gateway.remote_search(
                query,
                peer_id=peer_id,
                limit=limit,
                start=start,
                end=end,
                sender_id=sender_id,
                attachment_type=attachment_type,
            )
            remote = list(remote_result)
            remote_was_capped = len(remote) >= limit
            if len(remote) > limit:
                rejected_remote = True
            remote = remote[:limit]
            accepted_remote = [
                item
                for item in remote
                if _telegram_message_matches(
                    item,
                    peer_id=peer_id,
                    start=start,
                    end=end,
                    sender_id=sender_id,
                    attachment_type=attachment_type,
                )
            ]
            rejected_remote = rejected_remote or len(accepted_remote) != len(remote)
            async with self.database.sessions() as session:
                for item in accepted_remote:
                    saved = await upsert_message(session, item, "server_search")
                    remote_saved_ids.append(saved.id)
                await session.commit()
        except Exception:
            limitations.append("Telegram search was unavailable; cached keyword results were used")
        if rejected_remote:
            limitations.append("Some Telegram results were ignored because they exceeded the Ask scope")

        local_ids = [message.id for message, _title, _score in local_rows]
        ordered_ids = list(dict.fromkeys([*remote_saved_ids, *local_ids]))[:limit]
        async with self.database.sessions() as session:
            rows = list(
                (
                    await session.execute(
                        select(Message, Chat.title)
                        .join(Chat, Chat.id == Message.chat_id)
                        .where(
                            Message.id.in_(ordered_ids),
                            Message.account_id == ACCOUNT_ID,
                            Chat.account_id == ACCOUNT_ID,
                            Message.deleted_at.is_(None),
                        )
                    )
                ).all()
            ) if ordered_ids else []
        row_map = {message.id: (message, title) for message, title in rows}
        items = []
        for message_id in ordered_ids:
            row = row_map.get(message_id)
            if row is None or not _stored_message_matches(
                row[0],
                chat_id=chat_id,
                start=start,
                end=end,
                sender_id=sender_id,
                attachment_type=attachment_type,
            ):
                continue
            items.append(_message_snapshot(*row))
        message_ids = [int(item["local_message_id"]) for item in items]
        return AgentToolResult(
            name="search_messages",
            summary=f"找到 {len(items)} 条关键词相关消息。",
            items=items,
            evidence_ids=[f"message:{message_id}" for message_id in message_ids],
            message_ids=message_ids,
            truncated=remote_was_capped or len(local_rows) >= limit,
            limitations=limitations,
        )

    async def _get_messages(self, arguments: dict[str, Any]) -> AgentToolResult:
        if arguments.get("chat_id") is None:
            raise ValueError("chat_id is required")
        chat_id = _local_chat_id(arguments["chat_id"], field="chat_id")
        chat_id = self._effective_chat_id(chat_id)
        mode = _string_argument(arguments, "mode", required=True, maximum=16)
        if mode not in {"latest", "before", "context"}:
            raise ValueError("unsupported get_messages mode")
        limit = _bounded_int(arguments.get("limit"), default=30, maximum=MAX_HISTORY_RESULTS)
        before = (
            _integer_argument(
                arguments["before_message_id"], field="before_message_id", positive=True
            )
            if arguments.get("before_message_id") is not None
            else None
        )
        around = (
            _integer_argument(
                arguments["around_message_id"], field="around_message_id", positive=True
            )
            if arguments.get("around_message_id") is not None
            else None
        )
        if mode == "before" and before is None:
            raise ValueError("before_message_id is required for before mode")
        if mode == "context" and around is None:
            raise ValueError("around_message_id is required for context mode")
        async with self.database.sessions() as session:
            chat = await session.scalar(
                select(Chat).where(
                    Chat.account_id == ACCOUNT_ID,
                    Chat.id == chat_id,
                )
            )
            if chat is None:
                raise LookupError("dialog not found")
            peer_id = chat.peer_id
            title = chat.title
        page = await self.gateway.hydrate(
            peer_id,
            limit=limit,
            before_message_id=before if mode == "before" else None,
            around_message_id=around if mode == "context" else None,
        )
        raw_messages = list(page.messages)
        over_limit = len(raw_messages) > limit
        raw_messages = raw_messages[:limit]
        accepted_messages: list[TelegramMessage] = []
        seen_message_ids: set[int] = set()
        rejected_page = over_limit
        for item in raw_messages:
            message_id = getattr(item, "message_id", None)
            valid = (
                isinstance(message_id, int)
                and not isinstance(message_id, bool)
                and message_id > 0
                and item.peer_id == peer_id
                and (mode != "before" or (before is not None and message_id < before))
            )
            if not valid or message_id in seen_message_ids:
                rejected_page = True
                continue
            seen_message_ids.add(message_id)
            accepted_messages.append(item)
        async with self.database.sessions() as session:
            saved = [
                await upsert_message(session, item, "ask_scan") for item in accepted_messages
            ]
            if mode != "context" and not rejected_page:
                await add_history_segment(
                    session,
                    chat_id,
                    saved,
                    source="ask_scan",
                    reaches_latest=mode == "latest" and page.reaches_latest,
                    reaches_oldest=page.reaches_oldest,
                    bridge_message_id=before if mode == "before" else None,
                )
            await session.commit()
        in_scope = [
            message
            for message in saved
            if (self.scoped_start is None or _aware(message.sent_at) >= self.scoped_start)
            and (self.scoped_end is None or _aware(message.sent_at) <= self.scoped_end)
        ]
        items = [_message_snapshot(message, title) for message in in_scope]
        message_ids = [message.id for message in in_scope]
        limitations: list[str] = []
        if mode == "context":
            limitations.append(
                "Context pages are best-effort and do not prove continuous history coverage"
            )
        if rejected_page:
            limitations.append(
                "Some Telegram messages were ignored because they did not match the requested dialog or page"
            )
        return AgentToolResult(
            name="get_messages",
            summary=f"从 {title} 读取了 {len(items)} 条消息。",
            items=items,
            evidence_ids=[f"message:{message_id}" for message_id in message_ids],
            message_ids=message_ids,
            next_cursor=(
                str(min((item.message_id for item in accepted_messages), default=0))
                if (page.has_more or over_limit) and accepted_messages
                else None
            ),
            truncated=page.has_more or over_limit,
            limitations=limitations,
        )

    def _effective_chat_id(self, requested: int | None) -> int | None:
        if self.scoped_chat_id is None:
            return requested
        if requested is not None and requested != self.scoped_chat_id:
            raise PermissionError("tool call attempted to leave the selected dialog scope")
        return self.scoped_chat_id

    def _enforce_scope_many(self, chat_ids: list[int]) -> None:
        if self.scoped_chat_id is not None and any(
            chat_id != self.scoped_chat_id for chat_id in chat_ids
        ):
            raise PermissionError("tool call attempted to leave the selected dialog scope")


def safe_display_arguments(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    allowed: dict[str, tuple[str, ...]] = {
        "get_entity": (
            "operation",
            "query",
            "kinds",
            "pinned",
            "muted",
            "archived",
            "active_after",
            "limit", "chat_ids",
        ),
        "get_msg": (
            "operation", "query", "chat_id", "start", "end", "sender_id",
            "attachment_type", "before_message_id", "around_message_id", "limit",
        ),
    }
    if not isinstance(arguments, dict):
        return {}
    result: dict[str, Any] = {}
    for key in allowed.get(name, ()):
        if key not in arguments:
            continue
        value = arguments[key]
        if key == "query" and isinstance(value, str):
            result[key] = value[:160]
        elif key in {"start", "end", "active_after", "operation", "attachment_type"} and isinstance(value, str):
            result[key] = value[:64]
        elif key == "kinds" and isinstance(value, list):
            result[key] = [item for item in value[:3] if isinstance(item, str)]
        elif key == "chat_ids" and isinstance(value, list):
            result[key] = [
                item
                for item in value[:MAX_PEER_INFO]
                if isinstance(item, int) and not isinstance(item, bool)
            ]
        elif key in {"pinned", "muted", "archived"} and isinstance(value, bool):
            result[key] = value
        elif isinstance(value, int) and not isinstance(value, bool):
            result[key] = value
    return result


def _chat_snapshot(chat: Chat) -> dict[str, Any]:
    return {
        "chat_id": chat.id,
        "kind": chat.kind,
        "title": _safe_chat_title(chat),
        "username": chat.username,
        "pinned": chat.pinned,
        "muted": chat.muted,
        "archived": chat.archived,
        "bot": chat.bot,
        "unread_count": chat.unread_count,
        "last_message_at": _iso(chat.last_message_at),
    }


def _message_snapshot(message: Message, chat_title: str) -> dict[str, Any]:
    return {
        "evidence_id": f"message:{message.id}",
        "local_message_id": message.id,
        "chat_id": message.chat_id,
        "chat_title": (
            "未命名会话" if chat_title == str(message.peer_id) else chat_title
        ),
        "telegram_message_id": message.telegram_message_id,
        "sender_id": message.sender_id,
        "sender_name": message.sender_name,
        "sent_at": _iso(message.sent_at),
        "text": (message.text or "")[:500],
        "media_kind": message.media_kind,
    }


def _bounded_int(value: Any, *, default: int, maximum: int) -> int:
    if value is not None and (not isinstance(value, int) or isinstance(value, bool)):
        raise ValueError("limit must be an integer")
    parsed = default if value is None else value
    if parsed < 1 or parsed > maximum:
        raise ValueError(f"limit must be between 1 and {maximum}")
    return parsed


def _parse_datetime(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return _aware(value)
    if not isinstance(value, str):
        raise ValueError("date-time arguments must be ISO-8601 strings")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return _aware(parsed)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _max_datetime(first: datetime | None, second: datetime | None) -> datetime | None:
    values = [value for value in (first, second) if value is not None]
    return max(values) if values else None


def _min_datetime(first: datetime | None, second: datetime | None) -> datetime | None:
    values = [value for value in (first, second) if value is not None]
    return min(values) if values else None


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return _aware(value).isoformat()  # type: ignore[union-attr]
    return str(value)


def _string_argument(
    arguments: dict[str, Any],
    key: str,
    *,
    default: str = "",
    required: bool = False,
    maximum: int,
) -> str:
    value = arguments.get(key)
    if value is None:
        if required:
            raise ValueError(f"{key} is required")
        return default
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    value = value.strip()
    if len(value) > maximum:
        raise ValueError(f"{key} exceeds the {maximum}-character limit")
    return value


def _integer_argument(
    value: Any,
    *,
    field: str,
    positive: bool = False,
    nonzero: bool = False,
) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{field} must be an integer")
    if positive and value < 1:
        raise ValueError(f"{field} must be positive")
    if nonzero and value == 0:
        raise ValueError(f"{field} must be non-zero")
    return value


def _local_chat_id(value: Any, *, field: str) -> int:
    return _integer_argument(value, field=field, positive=True)


def _telegram_message_matches(
    item: TelegramMessage,
    *,
    peer_id: int | None,
    start: datetime | None,
    end: datetime | None,
    sender_id: int | None,
    attachment_type: str | None,
) -> bool:
    try:
        sent_at = _aware(item.sent_at)
        message_id = item.message_id
        item_peer_id = item.peer_id
    except (AttributeError, TypeError):
        return False
    if not isinstance(message_id, int) or isinstance(message_id, bool) or message_id < 1:
        return False
    if not isinstance(item_peer_id, int) or isinstance(item_peer_id, bool):
        return False
    if peer_id is not None and item_peer_id != peer_id:
        return False
    if sent_at is None or (start is not None and sent_at < start) or (
        end is not None and sent_at > end
    ):
        return False
    if sender_id is not None and item.sender_id != sender_id:
        return False
    return _attachment_matches(item.media_kind, item.text, attachment_type)


def _stored_message_matches(
    item: Message,
    *,
    chat_id: int | None,
    start: datetime | None,
    end: datetime | None,
    sender_id: int | None,
    attachment_type: str | None,
) -> bool:
    sent_at = _aware(item.sent_at)
    if chat_id is not None and item.chat_id != chat_id:
        return False
    if sent_at is None or (start is not None and sent_at < start) or (
        end is not None and sent_at > end
    ):
        return False
    if sender_id is not None and item.sender_id != sender_id:
        return False
    return _attachment_matches(item.media_kind, item.text, attachment_type)


def _attachment_matches(
    media_kind: str | None, text: str | None, attachment_type: str | None
) -> bool:
    if not attachment_type:
        return True
    category = attachment_type.casefold()
    if category == "image":
        return media_kind in {"photo", "image", "sticker"}
    if category == "file":
        return bool(media_kind and media_kind not in {"photo", "image", "sticker"})
    if category == "link":
        content = text or ""
        return "http://" in content.casefold() or "https://" in content.casefold()
    return media_kind == attachment_type


def _safe_chat_title(chat: Chat) -> str:
    return "未命名会话" if chat.title == str(chat.peer_id) else chat.title
