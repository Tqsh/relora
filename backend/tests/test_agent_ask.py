from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, AsyncIterator

import pytest

from relora.ai import (
    AgentConversation,
    AgentToolCall,
    AgentToolResult,
    AgentTurn,
    AiMessage,
    ModelStreamEvent,
)


@dataclass
class ScriptedAgentModel:
    turns: int = 0

    async def findings(
        self, question: str, messages: list[AiMessage]
    ) -> list[dict[str, Any]]:
        del question
        return [
            {"text": item.text, "evidence_ids": [item.evidence_id]}
            for item in messages[:2]
        ]

    async def synthesize(
        self, question: str, findings: list[dict[str, Any]]
    ) -> dict[str, Any]:
        del question
        evidence_ids = [
            value for finding in findings for value in finding["evidence_ids"]
        ]
        return {
            "answer": "plan",
            "claims": [
                {
                    "id": "claim-agent",
                    "text": "项目 alpha 有新的进展。",
                    "evidence_ids": evidence_ids[:1],
                }
            ],
        }

    def new_agent_conversation(self, system: str, user: str) -> AgentConversation:
        return AgentConversation(system, user)

    async def agent_turn(self, conversation, tools):  # type: ignore[no-untyped-def]
        del tools
        self.turns += 1
        if self.turns == 1:
            call = AgentToolCall(
                "call-search",
                "get_msg",
                {"operation": "search", "query": "project alpha", "chat_id": 1, "limit": 3},
            )
            conversation._append_assistant(
                content="先查询指定会话中的相关消息。",
                reasoning="private reasoning must never be exposed",
                tool_calls=[call],
            )
            return AgentTurn("先查询指定会话中的相关消息。", [call], "tool_calls")
        conversation._append_assistant(
            content="已有足够证据，开始回答。", reasoning="", tool_calls=[]
        )
        return AgentTurn("已有足够证据，开始回答。", [], "stop")

    async def stream_render(
        self, system: str, user: str
    ) -> AsyncIterator[ModelStreamEvent]:
        del system, user
        yield ModelStreamEvent(content_delta="项目 alpha 有新的进展。")
        yield ModelStreamEvent(content_delta=" [[claim:claim-agent]]")
        yield ModelStreamEvent(
            turn_completed=AgentTurn("", [], "stop")
        )


@pytest.mark.asyncio
async def test_agent_ask_persists_safe_trace_and_streams_cited_answer(
    authed_client, app
) -> None:
    client, _csrf = authed_client
    model = ScriptedAgentModel()
    app.state.chat_models._runtime = app.state.chat_models.snapshot().__class__(
        "injected", "scripted-agent", True, model
    )
    app.state.agent.set_ai_enabled(True)

    session = (await client.post("/api/v1/agent/sessions", json={})).json()
    created = await client.post(
        f"/api/v1/agent/sessions/{session['id']}/turns",
        json={"question": "alpha 有什么新进展？", "chat_id": 1, "max_scan_messages": 5},
    )
    assert created.status_code == 202, created.text
    run_id = created.json()["id"]
    for _ in range(100):
        snapshot = (await client.get(f"/api/v1/agent/runs/{run_id}")).json()
        if (
            snapshot["status"] not in {"queued", "scanning", "answering"}
            and snapshot["phase"] == "completed"
        ):
            break
        import asyncio

        await asyncio.sleep(0.01)

    assert snapshot["status"] == "partial"
    assert snapshot["coverage"]["complete"] is False
    assert snapshot["answer"]["answer"] == "项目 alpha 有新的进展。"
    assert snapshot["draft_answer"] == snapshot["answer"]["answer"]
    assert snapshot["trace_sequence"] == len(snapshot["activities"])
    types = [event["type"] for event in snapshot["activities"]]
    assert "ask.tool.started" in types
    assert "ask.tool.completed" in types
    assert "ask.answer.delta" in types
    assert types[-1] == "ask.answer.completed"
    serialized = json.dumps(snapshot, ensure_ascii=False)
    assert "private reasoning must never be exposed" not in serialized
    assert "[[claim:" not in serialized
    assert snapshot["evidence"][0]["kind"] == "message"


@pytest.mark.asyncio
async def test_agent_ask_sse_replays_after_cursor(authed_client, app) -> None:
    client, _csrf = authed_client
    model = ScriptedAgentModel()
    app.state.chat_models._runtime = app.state.chat_models.snapshot().__class__(
        "injected", "scripted-agent", True, model
    )
    app.state.agent.set_ai_enabled(True)
    session = (await client.post("/api/v1/agent/sessions", json={})).json()
    created = await client.post(
        f"/api/v1/agent/sessions/{session['id']}/turns",
        json={"question": "alpha", "chat_id": 1},
    )
    run_id = created.json()["id"]
    for _ in range(100):
        snapshot = (await client.get(f"/api/v1/agent/runs/{run_id}")).json()
        if (
            snapshot["status"] not in {"queued", "scanning", "answering"}
            and snapshot["phase"] == "completed"
        ):
            break
        import asyncio

        await asyncio.sleep(0.01)
    replay = await app.state.events.replay_trace(
        app.state.database, run_id, after=2
    )
    assert replay
    assert all(event["seq"] > 2 for event in replay)
    assert [event["seq"] for event in replay] == sorted(
        event["seq"] for event in replay
    )
