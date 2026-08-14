from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from relora.database import Database
from relora.events import EventBroker
from relora.models import AskRun, AskTraceEvent
from relora.schemas import AskRunView, ChatEvidenceView, Coverage, EvidenceView


async def _database_with_run(tmp_path) -> tuple[Database, str]:
    database = Database(f"sqlite+aiosqlite:///{(tmp_path / 'trace.db').as_posix()}")
    await database.initialize()
    run_id = "ask-trace-test"
    async with database.sessions() as session:
        session.add(
            AskRun(
                id=run_id,
                question="What changed?",
                coverage={"mode": "agent", "complete": False},
            )
        )
        await session.commit()
    return database, run_id


async def test_trace_is_durable_and_replays_after_per_run_cursor(tmp_path):
    database, run_id = await _database_with_run(tmp_path)
    broker = EventBroker()
    try:
        first = await broker.publish_trace(
            database,
            run_id,
            "ask.run.started",
            {"question_length": 13},
            phase="planning",
        )
        second = await broker.publish_trace(
            database,
            run_id,
            "ask.reasoning.summary",
            {"summary": "正在确定要查询的频道。"},
            phase="planning",
        )

        assert first["seq"] == 1
        assert second["seq"] == 2
        assert second["v"] == 1
        assert second["run_id"] == run_id

        # A fresh broker simulates an application restart: replay comes from SQLite.
        restarted = EventBroker()
        replay = await restarted.replay_trace(database, run_id, after=1)
        assert [event["seq"] for event in replay] == [2]
        assert replay[0]["data"] == {"summary": "正在确定要查询的频道。"}

        async with database.sessions() as session:
            run = await session.get(AskRun, run_id)
            rows = list(
                (
                    await session.scalars(
                        select(AskTraceEvent)
                        .where(AskTraceEvent.run_id == run_id)
                        .order_by(AskTraceEvent.sequence)
                    )
                ).all()
            )
        assert run is not None
        assert run.phase == "planning"
        assert run.trace_sequence == 2
        assert [row.sequence for row in rows] == [1, 2]
    finally:
        await database.close()


async def test_trace_subscription_uses_sequence_as_sse_id(tmp_path):
    database, run_id = await _database_with_run(tmp_path)
    broker = EventBroker()
    try:
        await broker.publish_trace(
            database,
            run_id,
            "ask.tool.started",
            {"tool": "find_dialogs"},
            phase="retrieving",
        )
        await broker.publish_trace(
            database,
            run_id,
            "ask.tool.completed",
            {"tool": "find_dialogs", "result_count": 2},
            phase="retrieving",
        )

        stream = broker.subscribe_trace(database, run_id, after=1)
        item = await anext(stream)
        await stream.aclose()
        assert item.startswith("id: 2\n")
        payload = json.loads(item.split("data: ", 1)[1])
        assert payload["seq"] == 2
        assert payload["type"] == "ask.tool.completed"
    finally:
        await database.close()


async def test_trace_rejects_private_reasoning_before_persistence(tmp_path):
    database, run_id = await _database_with_run(tmp_path)
    broker = EventBroker()
    try:
        with pytest.raises(ValueError, match="private field"):
            await broker.publish_trace(
                database,
                run_id,
                "ask.reasoning.summary",
                {"reasoning_content": "private chain of thought"},
            )
        assert await broker.replay_trace(database, run_id) == []
    finally:
        await database.close()


def test_ask_snapshot_supports_discriminated_message_and_chat_evidence():
    message = EvidenceView(
        id=3,
        message_id=9,
        quote="A cited message",
        claim_ids=["claim-1"],
        deleted=False,
        telegram_revision=1,
    )
    chat = ChatEvidenceView(
        id=4,
        chat_id=7,
        snapshot={"title": "Release channel", "participants_count": 42},
        observed_at="2026-08-12T08:00:00Z",
    )
    view = AskRunView(
        id="run",
        session_id="session",
        turn_index=1,
        question="question",
        status="answering",
        phase="rendering",
        answer={},
        draft_answer="draft",
        coverage=Coverage(mode="agent"),
        evidence=[message, chat],
        trace_sequence=5,
    )

    value = view.model_dump(mode="json")
    assert value["evidence"][0]["kind"] == "message"
    assert value["evidence"][0]["evidence_ref"] == "message:9"
    assert value["evidence"][1]["kind"] == "chat"
    assert value["evidence"][1]["evidence_ref"] == "chat:4"
    assert value["evidence"][1]["title"] == "Release channel"
