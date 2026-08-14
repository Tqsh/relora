from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from relora.agent import TelegramAgentToolExecutor, safe_display_arguments
from relora.models import Chat, HistorySegment, Message
from relora.telegram import TelegramMessage, TelegramPage, TelethonActor
from sqlalchemy import func, select


@pytest.mark.asyncio
async def test_agent_tools_enforce_selected_dialog_scope(app, gateway) -> None:
    database = app.state.database
    async with database.sessions() as session:
        alice = await session.scalar(select(Chat).where(Chat.peer_id == 100))
        updates = await session.scalar(select(Chat).where(Chat.peer_id == -200))
    assert alice is not None and updates is not None

    executor = TelegramAgentToolExecutor(
        database,
        gateway,
        scoped_chat_id=alice.id,
        scoped_start=None,
        scoped_end=None,
    )
    with pytest.raises(PermissionError):
        await executor.execute(
            "get_msg",
            {"operation": "search", "query": "发布", "chat_id": updates.id, "limit": 10},
        )
    with pytest.raises(PermissionError):
        await executor.execute(
            "get_msg",
            {"chat_id": updates.id, "operation": "latest", "limit": 10},
        )


@pytest.mark.asyncio
async def test_agent_message_search_returns_bounded_stable_evidence(app, gateway) -> None:
    executor = TelegramAgentToolExecutor(
        app.state.database,
        gateway,
        scoped_chat_id=None,
        scoped_start=None,
        scoped_end=None,
    )

    result = await executor.execute(
        "get_msg", {"operation": "search", "query": "project alpha", "limit": 3}
    )

    assert result.result_count == 3
    assert len(result.evidence_ids) == 3
    assert all(value.startswith("message:") for value in result.evidence_ids)
    assert result.observation()["untrusted_data"] is True
    assert gateway.search_calls[-1]["limit"] == 3


@pytest.mark.asyncio
async def test_agent_message_tool_intersects_date_scope(app, gateway) -> None:
    start = datetime.now(timezone.utc)
    executor = TelegramAgentToolExecutor(
        app.state.database,
        gateway,
        scoped_chat_id=None,
        scoped_start=start,
        scoped_end=None,
    )

    await executor.execute(
        "get_msg",
        {
            "operation": "search",
            "query": "project alpha",
            "start": "2000-01-01T00:00:00Z",
            "limit": 2,
        },
    )

    assert gateway.search_calls[-1]["start"] == start


@pytest.mark.asyncio
async def test_agent_context_does_not_claim_continuous_history(app, gateway) -> None:
    database = app.state.database
    async with database.sessions() as session:
        alice = await session.scalar(select(Chat).where(Chat.peer_id == 100))
    assert alice is not None
    executor = TelegramAgentToolExecutor(
        database,
        gateway,
        scoped_chat_id=alice.id,
        scoped_start=None,
        scoped_end=None,
    )

    result = await executor.execute(
        "get_msg",
        {
            "chat_id": alice.id,
            "operation": "context",
            "around_message_id": 8,
            "limit": 6,
        },
    )

    assert result.evidence_ids
    assert any("best-effort" in value for value in result.limitations)


@pytest.mark.asyncio
async def test_find_dialogs_is_bounded_and_returns_local_chat_evidence(app, gateway) -> None:
    executor = TelegramAgentToolExecutor(
        app.state.database,
        gateway,
        scoped_chat_id=None,
        scoped_start=None,
        scoped_end=None,
    )

    result = await executor.execute(
        "get_entity", {"operation": "search", "pinned": True, "limit": 1}
    )

    assert result.result_count == 1
    assert result.truncated is True
    assert result.evidence_ids == [f"chat:{result.items[0]['chat_id']}"]
    assert "peer_id" not in result.items[0]
    assert "access_hash" not in result.items[0]


@pytest.mark.asyncio
async def test_get_peer_info_maps_linked_peer_to_local_chat_id(app, gateway) -> None:
    database = app.state.database
    async with database.sessions() as session:
        alice = await session.scalar(select(Chat).where(Chat.peer_id == 100))
        updates = await session.scalar(select(Chat).where(Chat.peer_id == -200))
    assert alice is not None and updates is not None
    executor = TelegramAgentToolExecutor(
        database,
        gateway,
        scoped_chat_id=None,
        scoped_start=None,
        scoped_end=None,
    )

    result = await executor.execute(
        "get_entity", {"operation": "detail", "chat_ids": [updates.id]}
    )

    assert gateway.peer_info_calls[-1] == -200
    assert result.evidence_ids == [f"chat:{updates.id}"]
    assert result.items[0]["about"] == "Release announcements"
    assert result.items[0]["linked_chat_id"] == alice.id
    assert "peer_id" not in result.items[0]
    assert "linked_peer_id" not in result.items[0]
    assert "access_hash" not in repr(result.observation()).casefold()


@pytest.mark.asyncio
async def test_peer_info_failure_is_redacted_and_falls_back_to_catalog(
    app, gateway, monkeypatch
) -> None:
    database = app.state.database
    async with database.sessions() as session:
        updates = await session.scalar(select(Chat).where(Chat.peer_id == -200))
    assert updates is not None

    async def fail_with_secret(_peer_id: int):  # type: ignore[no-untyped-def]
        raise RuntimeError("api-key=should-never-leak")

    monkeypatch.setattr(gateway, "get_peer_info", fail_with_secret)
    executor = TelegramAgentToolExecutor(
        database,
        gateway,
        scoped_chat_id=None,
        scoped_start=None,
        scoped_end=None,
    )

    result = await executor.execute(
        "get_entity", {"operation": "detail", "chat_ids": [updates.id]}
    )

    assert result.items[0]["title"] == "Updates"
    assert result.limitations
    assert "should-never-leak" not in repr(result.observation())


@pytest.mark.asyncio
async def test_search_messages_revalidates_gateway_results_against_hard_scope(
    app, gateway, monkeypatch
) -> None:
    database = app.state.database
    async with database.sessions() as session:
        alice = await session.scalar(select(Chat).where(Chat.peer_id == 100))
    assert alice is not None
    now = datetime.now(timezone.utc)

    async def untrusted_search(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return [
            TelegramMessage(
                peer_id=100,
                message_id=901,
                sender_id=1,
                text="boundary valid",
                sent_at=now,
            ),
            TelegramMessage(
                peer_id=-200,
                message_id=902,
                sender_id=2,
                text="boundary wrong dialog",
                sent_at=now,
            ),
            TelegramMessage(
                peer_id=100,
                message_id=903,
                sender_id=1,
                text="boundary beyond provider limit",
                sent_at=now,
            ),
        ]

    monkeypatch.setattr(gateway, "remote_search", untrusted_search)
    executor = TelegramAgentToolExecutor(
        database,
        gateway,
        scoped_chat_id=alice.id,
        scoped_start=now.replace(hour=0, minute=0, second=0, microsecond=0),
        scoped_end=now.replace(hour=23, minute=59, second=59, microsecond=999999),
    )

    result = await executor.execute(
        "get_msg",
        {"operation": "search", "query": "boundary", "chat_id": alice.id, "limit": 2},
    )

    assert [item["telegram_message_id"] for item in result.items] == [901]
    assert result.truncated is True
    assert any("Ask scope" in value for value in result.limitations)
    async with database.sessions() as session:
        leaked = await session.scalar(
            select(Message).where(Message.telegram_message_id.in_([902, 903]))
        )
    assert leaked is None


@pytest.mark.asyncio
async def test_get_messages_rejects_cross_dialog_page_and_does_not_claim_coverage(
    app, gateway, monkeypatch
) -> None:
    database = app.state.database
    async with database.sessions() as session:
        alice = await session.scalar(select(Chat).where(Chat.peer_id == 100))
    assert alice is not None
    now = datetime.now(timezone.utc)

    async def malformed_page(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return TelegramPage(
            messages=[
                TelegramMessage(
                    peer_id=-200,
                    message_id=951,
                    sender_id=2,
                    text="wrong dialog",
                    sent_at=now,
                ),
                TelegramMessage(
                    peer_id=100,
                    message_id=950,
                    sender_id=1,
                    text="valid page item",
                    sent_at=now,
                ),
                TelegramMessage(
                    peer_id=100,
                    message_id=949,
                    sender_id=1,
                    text="over limit",
                    sent_at=now,
                ),
            ],
            has_more=False,
            reaches_latest=True,
            reaches_oldest=True,
            next_cursor=949,
        )

    monkeypatch.setattr(gateway, "hydrate", malformed_page)
    executor = TelegramAgentToolExecutor(
        database,
        gateway,
        scoped_chat_id=alice.id,
        scoped_start=None,
        scoped_end=None,
    )

    result = await executor.execute(
        "get_msg", {"chat_id": alice.id, "operation": "latest", "limit": 2}
    )

    assert [item["telegram_message_id"] for item in result.items] == [950]
    assert result.truncated is True
    assert result.next_cursor == "950"
    assert any("ignored" in value for value in result.limitations)
    async with database.sessions() as session:
        leaked = await session.scalar(
            select(Message).where(Message.telegram_message_id.in_([949, 951]))
        )
        segments = await session.scalar(
            select(func.count()).select_from(HistorySegment).where(
                HistorySegment.chat_id == alice.id
            )
        )
    assert leaked is None
    assert segments == 0


@pytest.mark.asyncio
async def test_tool_executor_rejects_unvalidated_or_unsafe_arguments(app, gateway) -> None:
    executor = TelegramAgentToolExecutor(
        app.state.database,
        gateway,
        scoped_chat_id=None,
        scoped_start=None,
        scoped_end=None,
    )

    with pytest.raises(ValueError, match="unsupported"):
        await executor.execute(
            "get_entity",
            {"operation": "search", "limit": 1, "session_path": "C:/secret.session"},
        )
    with pytest.raises(ValueError, match="boolean"):
        await executor.execute(
            "get_entity", {"operation": "search", "pinned": "false"}
        )
    with pytest.raises(ValueError, match="chat_id must be an integer"):
        await executor.execute(
            "get_msg", {"chat_id": "1", "operation": "latest"}
        )
    with pytest.raises(ValueError, match="between 1 and 50"):
        await executor.execute(
            "get_msg", {"operation": "search", "query": "x", "limit": 51}
        )

    shown = safe_display_arguments(
        "get_msg",
        {"operation": "search", "query": "x" * 500, "chat_id": 1, "limit": 2, "api_key": "secret"},
    )
    assert shown == {"operation": "search", "query": "x" * 160, "chat_id": 1, "limit": 2}


@pytest.mark.asyncio
async def test_telethon_peer_info_normalizes_megagroup_without_credentials(monkeypatch) -> None:
    from telethon import functions, types, utils

    class FakeChannel:
        def __init__(
            self,
            channel_id: int,
            peer_id: int,
            title: str,
            *,
            megagroup: bool,
        ) -> None:
            self.id = channel_id
            self.peer_id = peer_id
            self.title = title
            self.username = "private_username"
            self.access_hash = 123456789
            self.date = datetime.now(timezone.utc)
            self.broadcast = not megagroup
            self.megagroup = megagroup
            self.gigagroup = False
            self.forum = True
            self.verified = True
            self.scam = False
            self.fake = False
            self.restricted = False
            self.bot = False

    class FakeChat:
        pass

    class FakeUser:
        pass

    entity = FakeChannel(77, -10077, "Engineering", megagroup=True)
    linked = FakeChannel(88, -10088, "Engineering Discussion", megagroup=True)
    full = SimpleNamespace(
        about="Team updates",
        participants_count=321,
        linked_chat_id=88,
        common_chats_count=None,
    )
    requests: list[object] = []

    class FakeClient:
        async def get_entity(self, peer_id: int):  # type: ignore[no-untyped-def]
            assert peer_id == -10077
            return entity

        async def __call__(self, request):  # type: ignore[no-untyped-def]
            requests.append(request)
            return SimpleNamespace(full_chat=full, chats=[linked])

    monkeypatch.setattr(types, "Channel", FakeChannel)
    monkeypatch.setattr(types, "Chat", FakeChat)
    monkeypatch.setattr(types, "User", FakeUser)
    monkeypatch.setattr(
        functions.channels, "GetFullChannelRequest", lambda target: ("full-channel", target)
    )
    monkeypatch.setattr(utils, "get_peer_id", lambda target: target.peer_id)

    actor = object.__new__(TelethonActor)

    async def authorized() -> None:
        return None

    actor._require_authorized = authorized  # type: ignore[method-assign]
    actor._client = FakeClient()  # type: ignore[assignment]

    result = await actor.get_peer_info(-10077)

    assert requests == [("full-channel", entity)]
    assert result.kind == "group"
    assert result.participants_count == 321
    assert result.linked_peer_id == -10088
    assert result.linked_title == "Engineering Discussion"
    assert not hasattr(result, "access_hash")
