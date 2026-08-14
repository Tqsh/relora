from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select, text

from relora.ai import AgentConversation, AgentTurn, AiMessage, ModelStreamEvent
from relora.database import Database
from relora.models import Admin, AgentRun, AgentSession, Message


class NoEvidenceAgentModel:
    def __init__(self, gate: asyncio.Event | None = None) -> None:
        self.gate = gate
        self.prompts: list[str] = []
        self.tool_names: list[list[str]] = []

    def new_agent_conversation(self, system: str, user: str) -> AgentConversation:
        self.prompts.append(f"{system}\n{user}")
        return AgentConversation(system, user)

    async def agent_turn(self, conversation, tools):  # type: ignore[no-untyped-def]
        self.tool_names.append([item.name for item in tools])
        if self.gate is not None:
            await self.gate.wait()
        conversation._append_assistant(content="无需更多工具", reasoning="hidden", tool_calls=[])
        return AgentTurn("已判断查询类型。", [], "stop")

    async def findings(self, question: str, messages: list[AiMessage]):  # type: ignore[no-untyped-def]
        del question, messages
        return []

    async def synthesize(self, question: str, findings):  # type: ignore[no-untyped-def]
        del question, findings
        return {"answer": "", "claims": []}

    async def stream_render(self, system: str, user: str):  # type: ignore[no-untyped-def]
        del system, user
        yield ModelStreamEvent(turn_completed=AgentTurn("", [], "stop"))


def _enable_agent(app, model: NoEvidenceAgentModel) -> None:  # type: ignore[no-untyped-def]
    runtime_type = app.state.chat_models.snapshot().__class__
    app.state.chat_models._runtime = runtime_type("test", "native-tools", True, model)
    app.state.agent.set_ai_enabled(True)


async def _wait_terminal(client, run_id: str) -> dict:  # type: ignore[no-untyped-def]
    for _ in range(150):
        value = (await client.get(f"/api/v1/agent/runs/{run_id}")).json()
        if value["status"] not in {"queued", "scanning", "answering"}:
            return value
        await asyncio.sleep(0.01)
    raise AssertionError("agent run did not finish")


@pytest.mark.asyncio
async def test_agent_requires_ai_and_only_exposes_two_native_functions(
    app, authed_client
) -> None:
    client, _csrf = authed_client
    agent_session = (await client.post("/api/v1/agent/sessions", json={})).json()
    disabled = await client.post(
        f"/api/v1/agent/sessions/{agent_session['id']}/turns",
        json={"question": "帮我找找合肥的群"},
    )
    assert disabled.status_code == 409
    assert disabled.json()["detail"]["code"] == "AI_NOT_ENABLED"

    model = NoEvidenceAgentModel()
    _enable_agent(app, model)
    created = await client.post(
        f"/api/v1/agent/sessions/{agent_session['id']}/turns",
        json={"question": "帮我找找合肥的群"},
    )
    assert created.status_code == 202
    await _wait_terminal(client, created.json()["id"])
    assert model.tool_names == [["get_entity", "get_msg"]]
    assert "找合肥的群" in model.prompts[0]
    assert 'get_entity(operation="search"' in model.prompts[0]


@pytest.mark.asyncio
async def test_same_session_is_busy_while_different_sessions_run_in_parallel(
    app, authed_client
) -> None:
    client, _csrf = authed_client
    gate = asyncio.Event()
    _enable_agent(app, NoEvidenceAgentModel(gate))
    first_session = (await client.post("/api/v1/agent/sessions", json={})).json()
    second_session = (await client.post("/api/v1/agent/sessions", json={})).json()

    first = await client.post(
        f"/api/v1/agent/sessions/{first_session['id']}/turns",
        json={"question": "第一轮"},
    )
    assert first.status_code == 202
    busy = await client.post(
        f"/api/v1/agent/sessions/{first_session['id']}/turns",
        json={"question": "并发轮次"},
    )
    assert busy.status_code == 409
    assert busy.json()["detail"]["code"] == "AGENT_BUSY"
    parallel = await client.post(
        f"/api/v1/agent/sessions/{second_session['id']}/turns",
        json={"question": "另一个会话"},
    )
    assert parallel.status_code == 202
    gate.set()
    await _wait_terminal(client, first.json()["id"])
    await _wait_terminal(client, parallel.json()["id"])


@pytest.mark.asyncio
async def test_session_scope_inheritance_summary_and_delete_preserves_cache(
    app, authed_client
) -> None:
    client, _csrf = authed_client
    _enable_agent(app, NoEvidenceAgentModel())
    start = "2026-08-01T00:00:00Z"
    created_session = await client.post(
        "/api/v1/agent/sessions",
        json={"default_chat_id": 1, "default_start": start},
    )
    session_id = created_session.json()["id"]
    for index in range(1, 10):
        created = await client.post(
            f"/api/v1/agent/sessions/{session_id}/turns",
            json={"question": f"问题 {index}"},
        )
        assert created.status_code == 202
        await _wait_terminal(client, created.json()["id"])

    async with app.state.database.sessions() as database_session:
        owner = await database_session.get(AgentSession, session_id)
        ninth = await database_session.scalar(
            select(AgentRun).where(
                AgentRun.session_id == session_id, AgentRun.turn_index == 9
            )
        )
        cached_before = int(await database_session.scalar(select(func.count(Message.id))) or 0)
    assert owner is not None and ninth is not None
    assert ninth.chat_id == 1
    assert ninth.requested_start.replace(tzinfo=timezone.utc) == datetime(2026, 8, 1, tzinfo=timezone.utc)
    assert owner.summary_through_turn == 1
    assert "问题 1" in owner.summary

    deleted = await client.delete(f"/api/v1/agent/sessions/{session_id}")
    assert deleted.status_code == 204
    async with app.state.database.sessions() as database_session:
        assert await database_session.get(AgentSession, session_id) is None
        assert int(await database_session.scalar(select(func.count(Message.id))) or 0) == cached_before


@pytest.mark.asyncio
async def test_logs_and_export_never_include_message_quotes_or_private_reasoning(
    app, authed_client
) -> None:
    client, _csrf = authed_client
    _enable_agent(app, NoEvidenceAgentModel())
    agent_session = (await client.post("/api/v1/agent/sessions", json={})).json()
    created = await client.post(
        f"/api/v1/agent/sessions/{agent_session['id']}/turns",
        json={"question": "安全日志"},
    )
    run = await _wait_terminal(client, created.json()["id"])
    listing = await client.get("/api/v1/agent/logs")
    assert listing.status_code == 200
    assert any(item["run_id"] == run["id"] for item in listing.json())
    exported = await client.get(f"/api/v1/agent/logs/{run['id']}/export")
    serialized = json.dumps(exported.json(), ensure_ascii=False)
    assert "hidden" not in serialized
    assert "reasoning_content" not in serialized
    assert "system_prompt" not in serialized


@pytest.mark.asyncio
async def test_database_upgrade_migrates_each_legacy_run_and_drops_search_tables(
    tmp_path
) -> None:
    database = Database(
        f"sqlite+aiosqlite:///{(tmp_path / 'legacy-agent.db').as_posix()}"
    )
    await database.initialize()
    async with database.sessions() as session:
        session.add(Admin(id=1, username="admin", password_hash="legacy"))
        session.add(
            AgentRun(
                id="old-ask",
                session_id=None,
                turn_index=1,
                question="旧问题",
                status="complete",
                answer={"answer": "旧答案", "claims": []},
                coverage={"mode": "legacy", "complete": False},
            )
        )
        await session.execute(
            text("CREATE TABLE search_runs (id VARCHAR(64) PRIMARY KEY)")
        )
        await session.execute(
            text("CREATE TABLE search_results (id INTEGER PRIMARY KEY, run_id VARCHAR(64))")
        )
        await session.commit()

    await database.initialize()
    await database.initialize()
    async with database.sessions() as session:
        run = await session.get(AgentRun, "old-ask")
        owner = await session.get(AgentSession, "legacy-old-ask")
        tables = {
            str(value)
            for value in (
                await session.scalars(
                    text(
                        "SELECT name FROM sqlite_master WHERE type='table' "
                        "AND name IN ('search_runs','search_results')"
                    )
                )
            ).all()
        }
    assert run is not None and run.session_id == "legacy-old-ask"
    assert owner is not None and owner.turn_count == 1
    assert tables == set()
    await database.close()
