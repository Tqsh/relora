from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from sqlalchemy import func, select

from relora.ai import AiMessage
from relora.app import create_app
from relora.config import Settings
from relora.models import (
    AskBatch,
    AskRun,
    Attachment,
    Chat,
    Evidence,
    HistorySegment,
    Message,
    MessageSource,
    SemanticChunk,
    TodayItem,
    Tombstone,
)
from relora.repositories import add_history_segment, mark_deleted, upsert_message
from relora.services import _make_batches, _token_estimate
from relora.telegram import TelegramDialog, TelegramMessage


class EditingDuringFindingsModel:
    def __init__(self) -> None:
        self.hook = None

    async def findings(self, question: str, messages: list[AiMessage]) -> list[dict]:
        if self.hook:
            await self.hook()
        return [
            {
                "text": messages[0].text,
                "evidence_ids": [messages[0].evidence_id],
            }
        ] if messages else []

    async def synthesize(self, question: str, findings: list[dict]) -> dict:
        return {
            "answer": "old answer body",
            "claims": [
                {
                    "id": "claim-1",
                    "text": "old answer body",
                    "evidence_ids": findings[0]["evidence_ids"],
                }
            ] if findings else [],
        }


async def _wait_run(client, kind: str, run_id: str) -> dict:
    for _ in range(100):
        response = await client.get(f"/api/v1/{kind}/runs/{run_id}")
        assert response.status_code == 200, response.text
        value = response.json()
        if value["status"] not in {"queued", "searching_remote", "scanning", "answering"}:
            return value
        await asyncio.sleep(0.02)
    raise AssertionError(f"{kind} run did not finish")


async def test_setup_auth_and_csrf(client):
    health = await client.get("/api/v1/health")
    assert health.status_code == 200
    assert health.json()["capabilities"]["fts_tokenizer"] in {"trigram", "unicode61"}
    assert isinstance(health.json()["capabilities"]["vector_available"], bool)
    assert (await client.get("/api/v1/setup/status")).json()["requires_setup"]
    assert (
        await client.post("/api/v1/setup/admin", json={"password": "correct horse battery"})
    ).status_code == 201
    login = await client.get("/api/v1/auth/session")
    assert login.status_code == 200
    assert login.json()["username"] == "admin"
    assert (await client.post("/api/v1/cache/clear", json={})).status_code == 403
    client.headers["X-CSRF-Token"] = login.json()["csrf_token"]
    assert (await client.post("/api/v1/cache/clear", json={})).status_code == 200


async def test_startup_does_not_backfill_and_live_update_is_cached(
    app, authed_client, gateway
):
    client, _ = authed_client
    # Startup catches up updates and dialogs only; no history page was requested.
    assert gateway.catch_up_calls >= 1
    assert gateway.hydrate_calls == []
    await gateway.emit(
        TelegramMessage(
            peer_id=100,
            message_id=99,
            sender_id=1,
            text="live arrival",
            sent_at=datetime.now(timezone.utc),
        )
    )
    response = await client.get("/api/v1/chats/1/messages")
    assert response.status_code == 200
    assert response.json()["items"][0]["text"] == "live arrival"


async def test_hydrate_alias_returns_page_and_records_segment(app, authed_client, gateway):
    client, _ = authed_client
    response = await client.post(
        "/api/v1/chats/1/hydrate",
        json={"direction": "latest", "limit": 3},
    )
    assert response.status_code == 200, response.text
    assert len(response.json()["items"]) == 3
    response = await client.post(
        "/api/v1/chats/1/hydrate",
        json={"direction": "older", "cursor": "10", "limit": 3},
    )
    assert response.status_code == 200
    completed = await client.post(
        "/api/v1/chats/1/hydrate",
        json={"direction": "older", "cursor": "7", "limit": 20},
    )
    assert completed.status_code == 200
    assert completed.json()["coverage"]["complete"] is True
    assert completed.json()["coverage"]["actual_time_range"] is not None
    async with app.state.database.sessions() as session:
        assert await session.scalar(select(func.count(HistorySegment.id))) >= 1


async def test_remote_search_hit_does_not_extend_history_segment(
    app, authed_client, gateway
):
    client, _ = authed_client
    response = await client.post(
        "/api/v1/search/runs", json={"query": "alpha", "remote_limit": 2}
    )
    assert response.status_code == 202
    run = await _wait_run(client, "search", response.json()["id"])
    assert run["results"]
    assert run["coverage"]["complete"] is False
    async with app.state.database.sessions() as session:
        assert await session.scalar(select(func.count(HistorySegment.id))) == 0
        source = await session.scalar(
            select(MessageSource).where(MessageSource.source == "server_search")
        )
        assert source is not None


async def test_remote_search_applies_filters_before_result_limit(
    app, authed_client, gateway
):
    client, _ = authed_client
    now = datetime.now(timezone.utc)
    gateway.messages[100] = [
        TelegramMessage(
            peer_id=100,
            message_id=index,
            sender_id=999,
            text="filtered needle",
            sent_at=now - timedelta(minutes=index),
        )
        for index in range(1, 6)
    ] + [
        TelegramMessage(
            peer_id=100,
            message_id=10,
            sender_id=42,
            text="filtered needle matching sender",
            sent_at=now,
        )
    ]
    response = await client.post(
        "/api/v1/search/runs",
        json={
            "query": "filtered needle",
            "remote_limit": 1,
            "filters": {"chat_id": 1, "sender_id": 42},
        },
    )
    run = await _wait_run(client, "search", response.json()["id"])
    assert len(run["results"]) == 1
    assert run["results"][0]["sender_id"] == 42
    assert gateway.search_calls[-1]["sender_id"] == 42
    assert any("best-effort" in item for item in run["coverage"]["limitations"])


async def test_short_cjk_search_fallback(app, authed_client, gateway):
    client, _ = authed_client
    await gateway.emit(gateway.messages[-200][-1])
    response = await client.post("/api/v1/search/runs", json={"query": "发布"})
    run = await _wait_run(client, "search", response.json()["id"])
    assert any("发布" in item["text"] for item in run["results"])


async def test_ask_continue_uses_cursor_and_never_reprocesses_batches(
    app, authed_client, gateway
):
    client, _ = authed_client
    gateway.page_size = 3
    response = await client.post(
        "/api/v1/ask/runs",
        json={"question": "alpha", "chat_id": 1, "max_scan_messages": 3, "llm_batch_messages": 2},
    )
    assert response.status_code == 202
    first = await _wait_run(client, "ask", response.json()["id"])
    assert first["status"] == "partial", first
    first_cursor = first["coverage"]["remaining_cursor"]
    first_count = first["coverage"]["scanned_messages"]
    assert first_count == 3

    again = await client.post(f"/api/v1/ask/runs/{first['id']}/continue")
    assert again.status_code == 202
    for _ in range(100):
        second = (await client.get(f"/api/v1/ask/runs/{first['id']}")).json()
        if second["coverage"]["scanned_messages"] > first_count and second["status"] not in {
            "queued", "scanning", "answering"
        }:
            break
        await asyncio.sleep(0.02)
    else:
        raise AssertionError("continued ask did not append new work")
    assert second["coverage"]["scanned_messages"] == 6
    assert gateway.hydrate_calls[-1]["before_message_id"] == int(first_cursor)
    async with app.state.database.sessions() as session:
        batches = list(
            (
                await session.scalars(
                    select(AskBatch).where(AskBatch.run_id == first["id"]).order_by(AskBatch.batch_index)
                )
            ).all()
        )
        flattened = [item for batch in batches for item in batch.message_ids]
        assert len(flattened) == len(set(flattened)) == 6
        assert [batch.batch_index for batch in batches] == list(range(len(batches)))


async def test_settings_compatibility_shape(authed_client):
    client, _ = authed_client
    response = await client.patch(
        "/api/v1/settings", json={"theme": "dark", "cache_limit_bytes": 1234}
    )
    assert response.status_code == 200, response.text
    value = response.json()
    assert value["theme"] == "dark"
    assert value["cache_limit_bytes"] == 1234
    assert "ai_enabled" in value and "ai_provider" in value and "ai_model" in value


async def test_today_refreshes_bounded_window_and_latest_outgoing_clears_reply(
    authed_client, gateway
):
    client, _ = authed_client
    response = await client.get("/api/v1/today")
    assert response.status_code == 200, response.text
    value = response.json()
    assert gateway.hydrate_calls
    # Latest message in the private chat is outgoing, so older incoming messages do not need reply.
    sections = {section["key"]: section["items"] for section in value["sections"]}
    assert not any(item["chat_title"] == "Alice" for item in sections["needs_reply"])
    assert sections["important_updates"]


async def test_read_only_gateway_contract_has_no_read_ack(gateway):
    forbidden = {"send_read_acknowledge", "read_history", "send_message", "forward_messages"}
    assert forbidden.isdisjoint(set(dir(gateway)))
    assert gateway.read_ack_calls == 0


async def test_attachment_only_clear_never_deletes_message(app, authed_client, gateway):
    client, _ = authed_client
    media = gateway.messages[100][-1]
    media.media_kind = "document"
    media.media = {"name": "demo.txt", "mime_type": "text/plain", "size": 20, "id": "x"}
    await gateway.emit(media)
    page = await client.get("/api/v1/chats/1/messages")
    async with app.state.database.sessions() as session:
        attachment_id = await session.scalar(select(Attachment.id))
        before_count = await session.scalar(select(func.count(Message.id)))
    assert page.json()["items"][0]["media"]["id"] == attachment_id
    assert page.json()["items"][0]["media"]["local_attachment_id"] == attachment_id
    downloaded = await client.post(f"/api/v1/attachments/{attachment_id}/cache")
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.json()["content_url"].endswith(
        f"/attachments/{attachment_id}/content"
    )
    content = await client.get(downloaded.json()["content_url"])
    assert content.status_code == 200
    assert content.content == b"attachment:100:12"
    assert "attachment" in content.headers["content-disposition"].lower()
    cleared = await client.post("/api/v1/cache/clear", json={"attachments_only": True})
    assert cleared.status_code == 200
    assert cleared.json()["deleted_messages"] == 0
    async with app.state.database.sessions() as session:
        assert await session.scalar(select(func.count(Message.id))) == before_count
        attachment = await session.get(Attachment, attachment_id)
        assert attachment and not attachment.cached and attachment.local_path is None


async def test_tombstone_prevents_stale_history_resurrection(app, gateway):
    item = gateway.messages[100][-2]
    async with app.state.database.sessions() as session:
        saved = await upsert_message(session, item, "history_page")
        await mark_deleted(session, item.message_id, item.peer_id)
        await session.commit()
    async with app.state.database.sessions() as session:
        stale = await upsert_message(session, item, "history_page")
        await session.commit()
        assert stale.deleted_at is not None
        assert stale.text is None
        assert await session.scalar(select(func.count(Tombstone.id))) == 1


async def test_long_single_message_batches_stay_below_token_cap(app):
    async with app.state.database.sessions() as session:
        chat = await session.scalar(select(Chat).limit(1))
        message = Message(
            account_id="default",
            chat_id=chat.id,
            peer_id=chat.peer_id,
            telegram_message_id=999,
            text="长" * 5000,
            sent_at=datetime.now(timezone.utc),
        )
        session.add(message)
        await session.flush()
        batches = _make_batches([(message, chat.title)], max_messages=100, max_tokens=100)
        assert len(batches) > 2
        assert all(sum(_token_estimate(fragment) for _, _, fragment in batch) <= 100 for batch in batches)
        assert all(len({item.id for item, _, _ in batch}) <= 100 for batch in batches)
        await session.rollback()


async def test_complete_cached_range_can_answer_while_gateway_offline(
    app, authed_client, gateway
):
    client, _ = authed_client
    async with app.state.database.sessions() as session:
        saved = [
            await upsert_message(session, item, "history_page")
            for item in gateway.messages[100][-6:]
        ]
        await add_history_segment(
            session,
            saved[0].chat_id,
            saved,
            source="history_page",
            reaches_latest=True,
            reaches_oldest=True,
        )
        await session.commit()
    gateway.authorized = False
    response = await client.post(
        "/api/v1/ask/runs",
        json={
            "question": "alpha",
            "chat_id": 1,
            "start": gateway.messages[100][-6].sent_at.isoformat(),
            "end": gateway.messages[100][-1].sent_at.isoformat(),
            "max_scan_messages": 3,
        },
    )
    result = await _wait_run(client, "ask", response.json()["id"])
    assert result["status"] == "partial", result
    assert result["coverage"]["scanned_messages"] == 3
    continued = await client.post(f"/api/v1/ask/runs/{result['id']}/continue")
    assert continued.status_code == 202
    for _ in range(100):
        final = (await client.get(f"/api/v1/ask/runs/{result['id']}")).json()
        if final["status"] == "complete":
            break
        await asyncio.sleep(0.02)
    else:
        raise AssertionError(final)
    assert final["coverage"]["complete"] is True
    assert final["coverage"]["scanned_messages"] == 6


async def test_edit_invalidates_evidence_chunks_and_today(app, gateway):
    original = gateway.messages[100][-2]
    async with app.state.database.sessions() as session:
        message = await upsert_message(session, original, "history_page")
        segment = await add_history_segment(
            session, message.chat_id, [message], source="history_page"
        )
        run = AskRun(
            id="edit-test",
            question="alpha",
            status="complete",
            coverage={"mode": "cache", "complete": True},
        )
        session.add(run)
        await session.flush()
        session.add(
            Evidence(
                run_id=run.id,
                message_id=message.id,
                telegram_revision=message.source_revision,
                quote=message.text or "",
            )
        )
        session.add(
            SemanticChunk(
                chat_id=message.chat_id,
                segment_id=segment.id,
                first_message_id=message.telegram_message_id,
                last_message_id=message.telegram_message_id,
                text=message.text or "",
                message_ids=[message.id],
            )
        )
        session.add(
            TodayItem(
                local_date=original.sent_at.date().isoformat(),
                section="important_updates",
                message_id=message.id,
                chat_id=message.chat_id,
            )
        )
        await session.commit()
        local_id = message.id
    edited = replace(
        original,
        text="edited alpha content",
        edited_at=datetime.now(timezone.utc),
    )
    async with app.state.database.sessions() as session:
        result = await upsert_message(session, edited, "live_update")
        await session.commit()
        evidence = await session.scalar(select(Evidence).where(Evidence.message_id == local_id))
        assert result.source_revision == 2
        assert evidence and evidence.deleted and evidence.quote == ""
        assert await session.scalar(select(func.count(SemanticChunk.id))) == 0
        assert await session.scalar(select(func.count(TodayItem.id))) == 0


async def test_llm_batch_override_above_hard_cap_is_rejected(authed_client):
    client, _ = authed_client
    response = await client.post(
        "/api/v1/ask/runs",
        json={"question": "anything", "llm_batch_messages": 101},
    )
    assert response.status_code == 422


async def test_setup_and_settings_report_ai_off_until_explicit_consent(authed_client):
    client, _ = authed_client
    setup = await client.get("/api/v1/setup/status")
    settings = await client.get("/api/v1/settings")
    assert setup.json()["ai_enabled"] is False
    assert settings.json()["ai_enabled"] is False
    assert settings.json()["ai"]["enabled"] is False
    assert settings.json()["semantic_enabled"] is False


async def test_sync_status_has_real_timestamp_and_cache_size(authed_client):
    client, _ = authed_client
    response = await client.get("/api/v1/sync/status")
    assert response.status_code == 200
    value = response.json()
    assert value["last_synced_at"] is not None
    assert value["cache_size_bytes"] > 0


async def test_successful_verification_refreshes_contacts(authed_client, gateway):
    client, _ = authed_client
    before = gateway.contacts_calls
    response = await client.post("/api/v1/telegram/login/verify", json={"code": "12345"})
    assert response.status_code == 200
    assert gateway.contacts_calls == before + 1


async def test_rpc_login_errors_are_safely_mapped(authed_client, gateway):
    client, _ = authed_client
    secret = "SECRET-OTP-12345"
    InvalidCode = type("PhoneCodeInvalidError", (Exception,), {})

    async def invalid(_code):  # type: ignore[no-untyped-def]
        raise InvalidCode(secret)

    gateway.verify_code = invalid
    response = await client.post("/api/v1/telegram/login/verify", json={"code": "12345"})
    assert response.status_code == 400
    assert secret not in response.text

    FloodWait = type("FloodWaitError", (Exception,), {})

    async def flooded(_phone):  # type: ignore[no-untyped-def]
        raise FloodWait(f"{secret}: wait")

    gateway.send_code = flooded
    response = await client.post(
        "/api/v1/telegram/login/code", json={"phone": "+15555550100"}
    )
    assert response.status_code == 429
    assert secret not in response.text


async def test_unknown_chat_is_404_and_cached_context_never_claims_complete(
    app, authed_client, gateway
):
    client, _ = authed_client
    assert (await client.get("/api/v1/chats/999/messages")).status_code == 404
    await gateway.emit(gateway.messages[100][-1])
    async with app.state.database.sessions() as session:
        local_id = await session.scalar(select(Message.id).where(Message.peer_id == 100))
    context = await client.get(f"/api/v1/messages/{local_id}/context")
    assert context.status_code == 200
    assert context.json()["coverage"]["complete"] is False


async def test_chat_composite_cursor_has_no_duplicates_or_omissions(
    app, authed_client
):
    client, _ = authed_client
    shared_time = datetime.now(timezone.utc)
    async with app.state.database.sessions() as session:
        for index in range(6):
            session.add(
                Chat(
                    account_id="default",
                    peer_id=1000 + index,
                    title=f"cursor-{index}",
                    pinned=index < 3,
                    last_message_at=shared_time,
                )
            )
        await session.commit()
        expected = await session.scalar(select(func.count(Chat.id)))
    seen: list[int] = []
    cursor = None
    while True:
        params = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        page = (await client.get("/api/v1/chats", params=params)).json()
        seen.extend(item["id"] for item in page["items"])
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(seen) == len(set(seen)) == expected


async def test_incomplete_chat_ask_offline_returns_cache_only_partial(
    app, authed_client, gateway
):
    client, _ = authed_client
    await gateway.emit(gateway.messages[100][-2])

    async def offline(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise PermissionError("SECRET remote body")

    gateway.hydrate = offline
    response = await client.post(
        "/api/v1/ask/runs",
        json={"question": "alpha", "chat_id": 1, "max_scan_messages": 3},
    )
    result = await _wait_run(client, "ask", response.json()["id"])
    assert result["status"] == "partial"
    assert result["coverage"]["complete"] is False
    assert result["coverage"]["cached_messages"] >= 1
    assert result["coverage"]["remaining_cursor"] == "0"
    assert any("local cache" in value for value in result["coverage"]["limitations"])
    assert "SECRET" not in str(result)


async def test_global_ask_fetches_hit_context_without_extending_segments(
    app, authed_client, gateway
):
    client, _ = authed_client
    response = await client.post(
        "/api/v1/ask/runs",
        json={"question": "alpha", "max_scan_messages": 6},
    )
    result = await _wait_run(client, "ask", response.json()["id"])
    assert result["status"] == "complete"
    assert result["coverage"]["complete"] is False
    assert any(call["around_message_id"] is not None for call in gateway.hydrate_calls)
    async with app.state.database.sessions() as session:
        assert await session.scalar(select(func.count(HistorySegment.id))) == 0


async def test_today_group_reply_requires_replying_to_cached_outgoing_and_crossday_not_oldest(
    app, authed_client, gateway
):
    client, _ = authed_client
    now = datetime.now(timezone.utc)
    gateway.dialogs.extend(
        [
            TelegramDialog(peer_id=-300, kind="group", title="Reply to me", pinned=True, last_message_at=now),
            TelegramDialog(peer_id=-301, kind="group", title="Reply to other", pinned=True, last_message_at=now),
            TelegramDialog(peer_id=-302, kind="channel", title="Cross day", pinned=True, last_message_at=now),
        ]
    )
    gateway.messages[-300] = [
        TelegramMessage(peer_id=-300, message_id=1, sent_at=now - timedelta(minutes=2), text="mine", outgoing=True),
        TelegramMessage(peer_id=-300, message_id=2, sent_at=now, text="reply", reply_to_message_id=1),
    ]
    gateway.messages[-301] = [
        TelegramMessage(peer_id=-301, message_id=1, sent_at=now - timedelta(minutes=2), text="theirs"),
        TelegramMessage(peer_id=-301, message_id=2, sent_at=now, text="other reply", reply_to_message_id=1),
    ]
    gateway.messages[-302] = [
        TelegramMessage(peer_id=-302, message_id=1, sent_at=now - timedelta(days=2), text="yesterday"),
        TelegramMessage(peer_id=-302, message_id=2, sent_at=now, text="today"),
    ]
    value = (await client.get("/api/v1/today")).json()
    needs_reply = {
        item["chat_title"]
        for section in value["sections"]
        if section["key"] == "needs_reply"
        for item in section["items"]
    }
    assert "Reply to me" in needs_reply
    assert "Reply to other" not in needs_reply
    async with app.state.database.sessions() as session:
        cross_chat = await session.scalar(select(Chat).where(Chat.peer_id == -302))
        segment = await session.scalar(
            select(HistorySegment).where(HistorySegment.chat_id == cross_chat.id)
        )
        assert segment is not None and segment.reaches_oldest is False


async def test_today_dialog_cap_and_single_chat_failure_return_partial(
    authed_client, gateway
):
    client, _ = authed_client
    now = datetime.now(timezone.utc)
    # Existing two plus 199 prove that list_dialogs(201) was truncated to the
    # documented 200-dialog processing cap. Old dialogs avoid unnecessary hydrate RPCs.
    gateway.dialogs.extend(
        TelegramDialog(
            peer_id=5000 + index,
            kind="channel",
            title=f"old-{index}",
            last_message_at=now - timedelta(days=2),
        )
        for index in range(199)
    )
    original_hydrate = gateway.hydrate

    async def partly_broken(peer_id, **kwargs):  # type: ignore[no-untyped-def]
        if peer_id == -200:
            raise RuntimeError("one dialog is inaccessible")
        return await original_hydrate(peer_id, **kwargs)

    gateway.hydrate = partly_broken
    response = await client.get("/api/v1/today")
    assert response.status_code == 200, response.text
    coverage = response.json()["coverage"]
    assert coverage["complete"] is False
    assert any("200 Telegram dialogs" in item for item in coverage["limitations"])
    assert any("failed for 1 chat" in item for item in coverage["limitations"])


async def test_media_replacement_removes_old_cached_attachment(
    app, authed_client, gateway
):
    client, _ = authed_client
    original = replace(
        gateway.messages[100][-1],
        media_kind="document",
        media={
            "id": "old-file",
            "name": "old.txt",
            "mime_type": "text/plain",
            "size": 20,
        },
    )
    await gateway.emit(original)
    async with app.state.database.sessions() as session:
        old_attachment = await session.scalar(
            select(Attachment).join(Message).where(Message.peer_id == 100)
        )
        old_id = old_attachment.id
    cached = await client.post(f"/api/v1/attachments/{old_id}/cache")
    assert cached.status_code == 200
    async with app.state.database.sessions() as session:
        old_attachment = await session.get(Attachment, old_id)
        old_path = old_attachment.local_path
    assert __import__("pathlib").Path(old_path).exists()

    replacement = replace(
        original,
        edited_at=datetime.now(timezone.utc),
        media={
            "id": "new-file",
            "name": "new.txt",
            "mime_type": "text/plain",
            "size": 30,
        },
    )
    await gateway.emit(replacement)
    assert not __import__("pathlib").Path(old_path).exists()
    assert (await client.get(f"/api/v1/attachments/{old_id}/content")).status_code in {
        404,
        409,
    }
    async with app.state.database.sessions() as session:
        current = await session.scalar(
            select(Attachment).join(Message).where(Message.peer_id == 100)
        )
        assert current.telegram_file_id == "new-file"
        assert current.cached is False and current.local_path is None


async def test_edit_during_model_call_never_persists_stale_findings(tmp_path, gateway):
    model = EditingDuringFindingsModel()
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'race.db').as_posix()}",
        data_dir=tmp_path,
    )
    application = create_app(settings, gateway=gateway, chat_model=model)
    async with LifespanManager(application):
        async with AsyncClient(
            transport=ASGITransport(app=application), base_url="http://testclient"
        ) as client:
            setup = await client.post(
                "/api/v1/setup/admin", json={"password": "correct horse battery"}
            )
            client.headers["X-CSRF-Token"] = setup.json()["csrf_token"]
            original = gateway.messages[100][-2]
            async with application.state.database.sessions() as session:
                saved = await upsert_message(session, original, "history_page")
                await add_history_segment(
                    session,
                    saved.chat_id,
                    [saved],
                    reaches_latest=True,
                    reaches_oldest=True,
                )
                await session.commit()

            async def edit_message():
                async with application.state.database.sessions() as session:
                    await upsert_message(
                        session,
                        replace(
                            original,
                            text="edited while provider was running",
                            edited_at=datetime.now(timezone.utc),
                        ),
                        "live_update",
                    )
                    await session.commit()

            model.hook = edit_message
            application.state.ask.set_ai_enabled(True)
            response = await client.post(
                "/api/v1/ask/runs",
                json={
                    "question": "alpha",
                    "chat_id": 1,
                    "start": original.sent_at.isoformat(),
                    "end": original.sent_at.isoformat(),
                },
            )
            result = await _wait_run(client, "ask", response.json()["id"])
            assert result["status"] == "stale"
            assert result["answer"] == {}
            async with application.state.database.sessions() as session:
                batches = list(
                    (
                        await session.scalars(
                            select(AskBatch).where(AskBatch.run_id == result["id"])
                        )
                    ).all()
                )
                assert batches and all(
                    batch.status == "stale" and batch.findings == []
                    for batch in batches
                )
