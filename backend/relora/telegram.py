from __future__ import annotations

import asyncio
import contextlib
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from telethon.tl.functions.contacts import GetContactsRequest


@dataclass(slots=True)
class GatewayStatus:
    configured: bool
    connected: bool
    authorized: bool
    needs_password: bool = False
    user_id: int | None = None
    username: str | None = None
    display_name: str | None = None
    limitation: str | None = None


def _parse_proxy(url: str | None) -> tuple[Any, str, int] | None:
    """Parse RELORA_TELEGRAM_PROXY into a Telethon proxy tuple."""
    if not url:
        return None
    from urllib.parse import urlparse

    import socks

    parsed = urlparse(url)
    if parsed.scheme in {"socks5", "socks5h"}:
        proxy_type = socks.SOCKS5
    elif parsed.scheme == "socks4":
        proxy_type = socks.SOCKS4
    else:
        raise ValueError(
            f"Unsupported proxy scheme: {parsed.scheme!r}; use socks5:// or socks4://"
        )
    return (proxy_type, parsed.hostname, parsed.port)


@dataclass(slots=True)
class TelegramDialog:
    peer_id: int
    kind: str
    title: str
    username: str | None = None
    access_hash: int | None = None
    pinned: bool = False
    muted: bool = False
    archived: bool = False
    bot: bool = False
    unread_count: int = 0
    top_message_id: int | None = None
    last_message_at: datetime | None = None


@dataclass(slots=True)
class TelegramPeerInfo:
    """A deliberately small, read-only projection of Telegram full entities."""

    peer_id: int
    kind: str
    title: str
    username: str | None = None
    about: str | None = None
    participants_count: int | None = None
    created_at: datetime | None = None
    broadcast: bool = False
    megagroup: bool = False
    gigagroup: bool = False
    forum: bool = False
    verified: bool = False
    scam: bool = False
    fake: bool = False
    restricted: bool = False
    bot: bool = False
    common_chats_count: int | None = None
    linked_peer_id: int | None = None
    linked_title: str | None = None


@dataclass(slots=True)
class TelegramMessage:
    peer_id: int
    message_id: int
    sent_at: datetime
    sender_id: int | None = None
    sender_name: str | None = None
    text: str | None = None
    edited_at: datetime | None = None
    reply_to_message_id: int | None = None
    grouped_id: int | None = None
    outgoing: bool = False
    mentioned: bool = False
    media_kind: str | None = None
    media: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class TelegramPage:
    messages: list[TelegramMessage]
    has_more: bool
    reaches_latest: bool = False
    reaches_oldest: bool = False
    next_cursor: int | None = None


@dataclass(slots=True)
class DeletedMessage:
    message_id: int
    peer_id: int | None = None


MessageCallback = Callable[[TelegramMessage, str], Awaitable[None]]
DeleteCallback = Callable[[list[DeletedMessage]], Awaitable[None]]


class TelegramGateway(Protocol):
    async def start(
        self, on_message: MessageCallback | None = None, on_delete: DeleteCallback | None = None
    ) -> None: ...
    async def stop(self) -> None: ...
    async def status(self) -> GatewayStatus: ...
    async def send_code(self, phone: str) -> GatewayStatus: ...
    async def verify_code(self, code: str) -> GatewayStatus: ...
    async def verify_password(self, password: str) -> GatewayStatus: ...
    async def log_out(self) -> None: ...
    async def catch_up(self) -> None: ...
    async def list_dialogs(self, limit: int = 100) -> list[TelegramDialog]: ...
    async def list_contacts(self) -> list[dict[str, Any]]: ...
    async def get_peer_info(self, peer_id: int) -> TelegramPeerInfo: ...
    async def hydrate(
        self,
        peer_id: int,
        *,
        limit: int = 50,
        before_message_id: int | None = None,
        around_message_id: int | None = None,
    ) -> TelegramPage: ...
    async def remote_search(
        self,
        query: str,
        *,
        peer_id: int | None = None,
        limit: int = 200,
        start: datetime | None = None,
        end: datetime | None = None,
        sender_id: int | None = None,
        attachment_type: str | None = None,
    ) -> list[TelegramMessage]: ...
    async def download_attachment(
        self, peer_id: int, message_id: int, destination: Path
    ) -> Path: ...


class OfflineTelegramGateway:
    """A useful offline implementation; local cache features remain available."""

    async def start(self, on_message=None, on_delete=None) -> None:  # type: ignore[no-untyped-def]
        return None

    async def stop(self) -> None:
        return None

    async def status(self) -> GatewayStatus:
        return GatewayStatus(False, False, False, limitation="Telegram API credentials not configured")

    async def _offline(self, *_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise ConnectionError("Telegram is not configured or is offline")

    send_code = verify_code = verify_password = _offline

    async def log_out(self) -> None:
        return None

    async def catch_up(self) -> None:
        return None

    async def list_dialogs(self, limit: int = 100) -> list[TelegramDialog]:
        return []

    async def list_contacts(self) -> list[dict[str, Any]]:
        return []

    async def get_peer_info(self, peer_id: int) -> TelegramPeerInfo:
        return await self._offline(peer_id)

    hydrate = remote_search = _offline
    download_attachment = _offline


class SessionFileLock:
    """Cross-platform advisory lock preventing two actors from sharing a session."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._handle = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = self.path.open("a+b")
        self._handle.seek(0)
        self._handle.write(b"0")
        self._handle.flush()
        self._handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._handle.close()
            self._handle = None
            raise RuntimeError("Telegram session is already in use by another Relora process") from exc

    def release(self) -> None:
        if not self._handle:
            return
        with contextlib.suppress(OSError):
            self._handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        self._handle.close()
        self._handle = None


class TelethonActor:
    """The sole owner of a Telethon client. This class deliberately has no mutation API."""

    def __init__(
        self, api_id: int, api_hash: str, session_path: Path, proxy: str | None = None
    ) -> None:
        try:
            from telethon import TelegramClient
        except ImportError as exc:  # pragma: no cover - dependency is required in production
            raise RuntimeError("Telethon is required for Telegram connectivity") from exc

        session_path.parent.mkdir(parents=True, exist_ok=True)
        self._client = TelegramClient(
            str(session_path),
            api_id,
            api_hash,
            receive_updates=True,
            proxy=_parse_proxy(proxy),
        )
        self._operation_lock = asyncio.Lock()
        self._file_lock = SessionFileLock(session_path.with_suffix(".lock"))
        self._file_lock_acquired = False
        self._started = False
        self._phone: str | None = None
        self._phone_code_hash: str | None = None
        self._needs_password = False
        self._on_message: MessageCallback | None = None
        self._on_delete: DeleteCallback | None = None

    async def start(
        self, on_message: MessageCallback | None = None, on_delete: DeleteCallback | None = None
    ) -> None:
        if self._started:
            self._on_message = on_message or self._on_message
            self._on_delete = on_delete or self._on_delete
            return
        if not self._file_lock_acquired:
            await asyncio.to_thread(self._file_lock.acquire)
            self._file_lock_acquired = True
        self._on_message, self._on_delete = on_message, on_delete
        try:
            await self._client.connect()
            self._install_event_handlers()
            self._started = True
        except Exception:
            with contextlib.suppress(Exception):
                if self._client.is_connected():
                    await self._client.disconnect()
            if self._file_lock_acquired:
                await asyncio.to_thread(self._file_lock.release)
                self._file_lock_acquired = False
            raise

    async def stop(self) -> None:
        if self._client.is_connected():
            await self._client.disconnect()
        self._started = False
        if self._file_lock_acquired:
            await asyncio.to_thread(self._file_lock.release)
            self._file_lock_acquired = False

    async def _ensure_started(self) -> None:
        if not self._started:
            await self.start(self._on_message, self._on_delete)

    async def status(self) -> GatewayStatus:
        connected = self._client.is_connected()
        authorized = connected and await self._client.is_user_authorized()
        result = GatewayStatus(True, connected, authorized, self._needs_password)
        if authorized:
            me = await self._client.get_me()
            result.user_id = getattr(me, "id", None)
            result.username = getattr(me, "username", None)
            result.display_name = _entity_name(me)
        return result

    async def send_code(self, phone: str) -> GatewayStatus:
        await self._ensure_started()
        async with self._operation_lock:
            sent = await self._client.send_code_request(phone)
            self._phone = phone
            self._phone_code_hash = getattr(sent, "phone_code_hash", None)
            self._needs_password = False
        return await self.status()

    async def verify_code(self, code: str) -> GatewayStatus:
        if not self._phone:
            raise ValueError("send_code must be called before verify_code")
        await self._ensure_started()
        try:
            async with self._operation_lock:
                await self._client.sign_in(
                    phone=self._phone, code=code, phone_code_hash=self._phone_code_hash
                )
        except Exception as exc:
            # Avoid importing Telethon's complete error hierarchy at module import time.
            if exc.__class__.__name__ == "SessionPasswordNeededError":
                self._needs_password = True
                return await self.status()
            raise
        self._needs_password = False
        await self.catch_up()
        return await self.status()

    async def verify_password(self, password: str) -> GatewayStatus:
        await self._ensure_started()
        async with self._operation_lock:
            await self._client.sign_in(password=password)
        self._needs_password = False
        await self.catch_up()
        return await self.status()

    async def log_out(self) -> None:
        if self._client.is_connected() and await self._client.is_user_authorized():
            await self._client.log_out()
        self._phone = self._phone_code_hash = None
        self._needs_password = False

    async def catch_up(self) -> None:
        await self._ensure_started()
        if await self._client.is_user_authorized():
            await self._client.catch_up()

    async def list_dialogs(self, limit: int = 100) -> list[TelegramDialog]:
        await self._require_authorized()
        result: list[TelegramDialog] = []
        async for dialog in self._client.iter_dialogs(limit=limit):
            entity = dialog.entity
            kind = "channel" if getattr(dialog, "is_channel", False) else (
                "group" if getattr(dialog, "is_group", False) else "private"
            )
            notify = getattr(dialog, "notify_settings", None)
            result.append(
                TelegramDialog(
                    peer_id=int(dialog.id),
                    kind=kind,
                    title=str(dialog.name or _entity_name(entity)),
                    username=getattr(entity, "username", None),
                    access_hash=getattr(entity, "access_hash", None),
                    pinned=bool(getattr(dialog, "pinned", False)),
                    muted=_mute_active(getattr(notify, "mute_until", None)),
                    archived=getattr(dialog, "folder_id", None) == 1,
                    bot=bool(getattr(entity, "bot", False)),
                    unread_count=int(getattr(dialog, "unread_count", 0) or 0),
                    top_message_id=getattr(getattr(dialog, "message", None), "id", None),
                    last_message_at=_aware(getattr(getattr(dialog, "message", None), "date", None)),
                )
            )
        return result

    async def list_contacts(self) -> list[dict[str, Any]]:
        await self._require_authorized()
        result = await self._client(GetContactsRequest(hash=0))
        return [
            {
                "id": int(contact.id),
                "name": _entity_name(contact),
                "username": getattr(contact, "username", None),
                "phone": getattr(contact, "phone", None),
                "bot": bool(getattr(contact, "bot", False)),
            }
            for contact in result.users
        ]

    async def get_peer_info(self, peer_id: int) -> TelegramPeerInfo:
        """Read normalized full-entity metadata without exposing Telegram credentials."""

        await self._require_authorized()
        from telethon import functions, types, utils

        entity = await self._client.get_entity(peer_id)
        full_entity: Any | None = None
        linked_entity: Any | None = None
        kind = "private"
        if isinstance(entity, types.Channel):
            # Telethon represents supergroups with ``Channel`` too. Keep the
            # public projection aligned with Relora's dialog taxonomy instead
            # of reporting every megagroup as a broadcast channel.
            kind = (
                "group"
                if bool(getattr(entity, "megagroup", False))
                or bool(getattr(entity, "gigagroup", False))
                else "channel"
            )
            response = await self._client(functions.channels.GetFullChannelRequest(entity))
            full_entity = response.full_chat
            linked_id = getattr(full_entity, "linked_chat_id", None)
            if linked_id is not None:
                linked_entity = next(
                    (item for item in response.chats if getattr(item, "id", None) == linked_id),
                    None,
                )
        elif isinstance(entity, types.Chat):
            kind = "group"
            response = await self._client(functions.messages.GetFullChatRequest(entity.id))
            full_entity = response.full_chat
        elif isinstance(entity, types.User):
            response = await self._client(functions.users.GetFullUserRequest(entity))
            full_entity = response.full_user

        participant_count = getattr(full_entity, "participants_count", None)
        if participant_count is None:
            participant_count = getattr(entity, "participants_count", None)

        linked_peer_id: int | None = None
        if linked_entity is not None:
            with contextlib.suppress(TypeError, ValueError):
                linked_peer_id = int(utils.get_peer_id(linked_entity))

        return TelegramPeerInfo(
            peer_id=int(utils.get_peer_id(entity)),
            kind=kind,
            title=_entity_name(entity),
            username=getattr(entity, "username", None),
            about=getattr(full_entity, "about", None),
            participants_count=(
                int(participant_count) if participant_count is not None else None
            ),
            created_at=_aware(getattr(entity, "date", None)),
            broadcast=bool(getattr(entity, "broadcast", False)),
            megagroup=bool(getattr(entity, "megagroup", False)),
            gigagroup=bool(getattr(entity, "gigagroup", False)),
            forum=bool(getattr(entity, "forum", False)),
            verified=bool(getattr(entity, "verified", False)),
            scam=bool(getattr(entity, "scam", False)),
            fake=bool(getattr(entity, "fake", False)),
            restricted=bool(getattr(entity, "restricted", False)),
            bot=bool(getattr(entity, "bot", False)),
            common_chats_count=(
                int(getattr(full_entity, "common_chats_count"))
                if getattr(full_entity, "common_chats_count", None) is not None
                else None
            ),
            linked_peer_id=linked_peer_id,
            linked_title=_entity_name(linked_entity) if linked_entity is not None else None,
        )

    async def hydrate(
        self,
        peer_id: int,
        *,
        limit: int = 50,
        before_message_id: int | None = None,
        around_message_id: int | None = None,
    ) -> TelegramPage:
        await self._require_authorized()
        entity = await self._client.get_input_entity(peer_id)
        messages: list[Any]
        if around_message_id is not None:
            half = max(1, limit // 2)
            older = [
                item async for item in self._client.iter_messages(
                    entity, limit=half, offset_id=around_message_id
                )
            ]
            target = await self._client.get_messages(entity, ids=around_message_id)
            newer = [
                item async for item in self._client.iter_messages(
                    entity,
                    limit=half,
                    min_id=around_message_id,
                    reverse=True,
                )
            ]
            messages = older + ([target] if target else []) + newer
        else:
            messages = [
                item async for item in self._client.iter_messages(
                    entity, limit=limit + 1, offset_id=before_message_id or 0
                )
            ]
        has_more = len(messages) > limit
        messages = messages[:limit]
        converted = [await self._convert_message(message) for message in messages if message]
        converted.sort(key=lambda item: (item.sent_at, item.message_id), reverse=True)
        return TelegramPage(
            messages=converted,
            has_more=has_more,
            reaches_latest=before_message_id is None and around_message_id is None,
            reaches_oldest=not has_more and around_message_id is None,
            next_cursor=min((item.message_id for item in converted), default=None),
        )

    async def remote_search(
        self,
        query: str,
        *,
        peer_id: int | None = None,
        limit: int = 200,
        start: datetime | None = None,
        end: datetime | None = None,
        sender_id: int | None = None,
        attachment_type: str | None = None,
    ) -> list[TelegramMessage]:
        await self._require_authorized()
        entity = await self._client.get_input_entity(peer_id) if peer_id is not None else None
        result: list[TelegramMessage] = []
        # Continue beyond the first raw page until enough filtered results have been
        # collected. Telegram's media filters do not map exactly to Relora's UI
        # categories, so canonical matching remains post-conversion within a bounded
        # upstream scan.
        scan_limit = max(limit, min(5000, max(500, limit * 10)))
        kwargs: dict[str, Any] = {"search": query, "limit": scan_limit}
        if end is not None:
            kwargs["offset_date"] = _aware(end)
        if sender_id is not None:
            kwargs["from_user"] = sender_id
        if attachment_type and attachment_type.casefold() == "link":
            from telethon.tl.types import InputMessagesFilterUrl

            kwargs["filter"] = InputMessagesFilterUrl()
        requested_start = _aware(start)
        requested_end = _aware(end)
        async for message in self._client.iter_messages(entity, **kwargs):
            converted = await self._convert_message(message)
            sent_at = _aware(converted.sent_at)
            if requested_end is not None and sent_at and sent_at > requested_end:
                continue
            if requested_start is not None and sent_at and sent_at < requested_start:
                break
            if sender_id is not None and converted.sender_id != sender_id:
                continue
            if not _media_category_matches(converted, attachment_type):
                continue
            result.append(converted)
            if len(result) >= limit:
                break
        return result

    async def download_attachment(
        self, peer_id: int, message_id: int, destination: Path
    ) -> Path:
        """Download media bytes without acknowledging the message as read."""
        await self._require_authorized()
        destination.parent.mkdir(parents=True, exist_ok=True)
        entity = await self._client.get_input_entity(peer_id)
        message = await self._client.get_messages(entity, ids=message_id)
        if not message or not getattr(message, "media", None):
            raise FileNotFoundError("Telegram message has no downloadable media")
        downloaded = await self._client.download_media(message, file=str(destination))
        if not downloaded:
            raise FileNotFoundError("Telegram media download failed")
        return Path(downloaded)

    async def _require_authorized(self) -> None:
        await self._ensure_started()
        if not await self._client.is_user_authorized():
            raise PermissionError("Telegram login is required")

    def _install_event_handlers(self) -> None:
        from telethon import events

        async def on_new(event) -> None:  # type: ignore[no-untyped-def]
            if self._on_message:
                await self._on_message(await self._convert_message(event.message), "live_update")

        async def on_edit(event) -> None:  # type: ignore[no-untyped-def]
            if self._on_message:
                await self._on_message(await self._convert_message(event.message), "live_update")

        async def on_delete(event) -> None:  # type: ignore[no-untyped-def]
            if self._on_delete:
                await self._on_delete(
                    [DeletedMessage(int(mid), getattr(event, "chat_id", None)) for mid in event.deleted_ids]
                )

        self._client.add_event_handler(on_new, events.NewMessage())
        self._client.add_event_handler(on_edit, events.MessageEdited())
        self._client.add_event_handler(on_delete, events.MessageDeleted())

    async def _convert_message(self, message: Any) -> TelegramMessage:
        from telethon import utils

        peer_id = int(utils.get_peer_id(message.peer_id))
        sender = getattr(message, "sender", None)
        media_kind, media = _media_metadata(message)
        reply = getattr(message, "reply_to", None)
        return TelegramMessage(
            peer_id=peer_id,
            message_id=int(message.id),
            sent_at=_aware(message.date) or datetime.now(timezone.utc),
            sender_id=getattr(message, "sender_id", None),
            sender_name=_entity_name(sender) if sender else None,
            text=getattr(message, "message", None),
            edited_at=_aware(getattr(message, "edit_date", None)),
            reply_to_message_id=getattr(reply, "reply_to_msg_id", None),
            grouped_id=getattr(message, "grouped_id", None),
            outgoing=bool(getattr(message, "out", False)),
            mentioned=bool(getattr(message, "mentioned", False)),
            media_kind=media_kind,
            media=media,
        )


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _mute_active(value: Any) -> bool:
    if value is None:
        return False
    now = datetime.now(timezone.utc)
    if isinstance(value, datetime):
        mute_until = _aware(value)
        return bool(mute_until and mute_until > now)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) > now.timestamp()
    return False


def _media_category_matches(
    message: TelegramMessage, attachment_type: str | None
) -> bool:
    if not attachment_type:
        return True
    category = attachment_type.casefold()
    if category == "image":
        return message.media_kind in {"photo", "image", "sticker"}
    if category == "file":
        return bool(
            message.media_kind
            and message.media_kind not in {"photo", "image", "sticker"}
        )
    if category == "link":
        return bool(re.search(r"https?://|www\.", message.text or "", re.IGNORECASE))
    return message.media_kind == attachment_type


def _entity_name(entity: Any) -> str:
    if entity is None:
        return ""
    title = getattr(entity, "title", None)
    if title:
        return str(title)
    return " ".join(
        part for part in (getattr(entity, "first_name", None), getattr(entity, "last_name", None)) if part
    ) or str(getattr(entity, "username", ""))


def _media_metadata(message: Any) -> tuple[str | None, dict[str, Any]]:
    file = getattr(message, "file", None)
    if not file:
        return None, {}
    kind = "document"
    for candidate in ("photo", "video", "voice", "audio", "gif", "sticker"):
        if getattr(message, candidate, None):
            kind = candidate
            break
    return kind, {
        "name": getattr(file, "name", None),
        "mime_type": getattr(file, "mime_type", None),
        "size": getattr(file, "size", None),
        # Not a durable download credential; retained only as presentation metadata.
        "id": getattr(file, "id", None),
    }
