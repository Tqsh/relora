from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
import pytest
from asgi_lifespan import LifespanManager

from relora.ai import (
    AgentConversation,
    AgentToolCall,
    AgentTurn,
    AiMessage,
    AiProviderError,
    ChatModelManager,
    DeepSeekChatModel,
    DeterministicChatModel,
    ModelStreamEvent,
)
from relora.app import create_app
from relora.config import Settings
from relora.models import AppSetting
from relora.services import _safe_error


def _message() -> AiMessage:
    return AiMessage(
        evidence_id="message:1",
        text="发布窗口改到周五",
        chat_title="产品讨论",
        sender_name="林悦",
        sent_at="2026-08-12T09:00:00+00:00",
    )


async def test_database_engine_hides_bound_parameters(app):
    assert app.state.database.engine.sync_engine.hide_parameters is True


async def test_deepseek_uses_fixed_json_request_and_retries_empty_content_once():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        content = "" if len(requests) == 1 else json.dumps(
            {"findings": [{"text": "窗口改期", "evidence_ids": ["message:1"]}]}
        )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": content}}]},
        )

    model = DeepSeekChatModel(
        "secret-key",
        "deepseek-v4-flash",
        transport=httpx.MockTransport(handler),
    )

    findings = await model.findings("什么时候发布？", [_message()])

    assert findings == [{"text": "窗口改期", "evidence_ids": ["message:1"]}]
    assert len(requests) == 2
    assert all(
        str(request.url) == "https://api.deepseek.com/chat/completions"
        for request in requests
    )
    body = json.loads(requests[0].content)
    assert requests[0].headers["Authorization"] == "Bearer secret-key"
    assert body["model"] == "deepseek-v4-flash"
    assert body["max_tokens"] == 4096
    assert body["thinking"] == {"type": "disabled"}
    assert body["response_format"] == {"type": "json_object"}
    assert body["temperature"] == 0


async def test_deepseek_empty_response_stops_after_single_retry():
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"choices": [{"message": {"content": ""}}]})

    model = DeepSeekChatModel("secret-key", transport=httpx.MockTransport(handler))

    with pytest.raises(AiProviderError) as raised:
        await model.synthesize("问题", [])

    assert calls == 2
    assert raised.value.code == "empty_response"


async def test_deepseek_validation_and_runtime_configuration_are_separate():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {"id": "deepseek-v4-flash"},
                    {"id": "deepseek-v4-pro"},
                ],
            },
        )

    manager = ChatModelManager(deepseek_transport=httpx.MockTransport(handler))
    before = manager.snapshot()

    await manager.validate_deepseek("secret-key", "deepseek-v4-pro")

    assert manager.snapshot() is before
    assert isinstance(before.model, DeterministicChatModel)
    assert requests[0].method == "GET"
    assert str(requests[0].url) == "https://api.deepseek.com/models"
    assert requests[0].headers["Authorization"] == "Bearer secret-key"

    manager.configure("deepseek", "deepseek-v4-pro", "secret-key")
    after = manager.snapshot()
    assert after is not before
    assert after.provider == "deepseek"
    assert after.model_name == "deepseek-v4-pro"
    assert after.configured is True
    assert isinstance(after.model, DeepSeekChatModel)
    assert before.configured is False

    manager.configure("disabled")
    assert manager.configured is False
    assert isinstance(manager.snapshot().model, DeterministicChatModel)


async def test_deepseek_errors_are_categorized_without_response_details():
    leaked = "secret-key https://api.deepseek.com/private"

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": leaked}})

    manager = ChatModelManager(deepseek_transport=httpx.MockTransport(handler))

    with pytest.raises(AiProviderError) as raised:
        await manager.validate_deepseek("secret-key", "deepseek-v4-flash")

    assert raised.value.code == "authentication_failed"
    persisted = _safe_error(raised.value)
    assert persisted == "authentication_failed: AI provider authentication failed"
    assert "secret-key" not in str(raised.value)
    assert "secret-key" not in persisted
    assert "api.deepseek.com" not in persisted


@pytest.mark.parametrize(
    ("status_code", "expected_code"),
    [
        (402, "insufficient_balance"),
        (429, "rate_limited"),
        (503, "unavailable"),
    ],
)
async def test_deepseek_http_errors_are_safely_categorized(
    status_code: int, expected_code: str
):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code,
            json={"error": {"message": "secret provider response"}},
        )

    model = DeepSeekChatModel(
        "secret-key", transport=httpx.MockTransport(handler)
    )

    with pytest.raises(AiProviderError) as raised:
        await model.findings("问题", [_message()])

    assert raised.value.code == expected_code
    assert "secret" not in str(raised.value)


@pytest.mark.parametrize(
    ("failure", "expected_code"),
    [
        ("timeout", "unavailable"),
        ("invalid_json", "invalid_response"),
    ],
)
async def test_deepseek_transport_and_json_errors_are_safely_categorized(
    failure: str, expected_code: str
):
    def handler(request: httpx.Request) -> httpx.Response:
        if failure == "timeout":
            raise httpx.ReadTimeout("secret timeout detail", request=request)
        return httpx.Response(200, content=b"not-json")

    model = DeepSeekChatModel(
        "secret-key", transport=httpx.MockTransport(handler)
    )

    with pytest.raises(AiProviderError) as raised:
        await model.synthesize("问题", [])

    assert raised.value.code == expected_code
    assert "secret" not in str(raised.value)


class SwitchingChatModel:
    def __init__(self) -> None:
        self.manager: ChatModelManager | None = None
        self.findings_calls = 0
        self.synthesize_calls = 0
        self.agent_turns = 0

    def new_agent_conversation(self, system: str, user: str) -> AgentConversation:
        return AgentConversation(system, user)

    async def agent_turn(self, conversation, tools):  # type: ignore[no-untyped-def]
        del tools
        self.agent_turns += 1
        if self.agent_turns == 1:
            assert self.manager is not None
            self.manager.configure("disabled")
            call = AgentToolCall(
                "call-snapshot",
                "get_msg",
                {"operation": "search", "query": "alpha", "chat_id": 1, "limit": 3},
            )
            conversation._append_assistant(content="查询", reasoning="", tool_calls=[call])
            return AgentTurn("查询消息", [call], "tool_calls")
        conversation._append_assistant(content="完成", reasoning="", tool_calls=[])
        return AgentTurn("证据充分", [], "stop")

    async def stream_render(
        self, system: str, user: str
    ) -> AsyncIterator[ModelStreamEvent]:
        del system, user
        yield ModelStreamEvent(content_delta="snapshot answer [[claim:claim-1]]")
        yield ModelStreamEvent(turn_completed=AgentTurn("", [], "stop"))

    async def findings(
        self, _question: str, messages: list[AiMessage]
    ) -> list[dict[str, Any]]:
        self.findings_calls += 1
        return [
            {"text": message.text, "evidence_ids": [message.evidence_id]}
            for message in messages[:1]
        ]

    async def synthesize(
        self, _question: str, findings: list[dict[str, Any]]
    ) -> dict[str, Any]:
        self.synthesize_calls += 1
        return {
            "answer": "snapshot answer",
            "claims": [
                {
                    "id": "claim-1",
                    "text": "snapshot claim",
                    "evidence_ids": findings[0]["evidence_ids"],
                }
            ]
            if findings
            else [],
        }


class FailingTopicsModel:
    async def findings(
        self, _question: str, _messages: list[AiMessage]
    ) -> list[dict[str, Any]]:
        raise AiProviderError("rate_limited", "AI provider rate limit reached")

    async def synthesize(
        self, _question: str, _findings: list[dict[str, Any]]
    ) -> dict[str, Any]:
        raise AssertionError("Today topic generation does not synthesize")


async def _setup_client(application):  # type: ignore[no-untyped-def]
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://testclient"
    )
    setup = await client.post(
        "/api/v1/setup/admin", json={"password": "correct horse battery"}
    )
    client.headers["X-CSRF-Token"] = setup.json()["csrf_token"]
    return client


async def _wait_ask(client: httpx.AsyncClient, run_id: str) -> dict[str, Any]:
    for _ in range(100):
        value = (await client.get(f"/api/v1/agent/runs/{run_id}")).json()
        if value["status"] not in {"queued", "scanning", "answering"}:
            return value
        await asyncio.sleep(0.02)
    raise AssertionError("ask run did not finish")


async def test_ask_run_keeps_one_model_snapshot_during_hot_switch(
    tmp_path: Path, gateway
):
    model = SwitchingChatModel()
    application = create_app(
        Settings(
            database_url=f"sqlite+aiosqlite:///{(tmp_path / 'snapshot.db').as_posix()}",
            data_dir=tmp_path,
        ),
        gateway=gateway,
        chat_model=model,
    )
    model.manager = application.state.chat_models

    async with LifespanManager(application):
        client = await _setup_client(application)
        try:
            application.state.agent.set_ai_enabled(True)
            agent_session = (await client.post("/api/v1/agent/sessions", json={})).json()
            created = await client.post(
                f"/api/v1/agent/sessions/{agent_session['id']}/turns",
                json={
                    "question": "alpha",
                    "chat_id": 1,
                    "max_scan_messages": 3,
                    "llm_batch_messages": 1,
                },
            )
            result = await _wait_ask(client, created.json()["id"])
        finally:
            await client.aclose()

    assert result["answer"]["answer"] == "snapshot answer"
    assert model.findings_calls >= 1
    assert model.synthesize_calls >= 1
    assert application.state.chat_models.configured is False


@pytest.mark.skip(
    reason="Today per-dialog history hydration is temporarily disabled (cache-only mode); "
    "re-enable along with the hydrate loop in TodayService._refresh_window"
)
async def test_today_provider_failure_keeps_rule_sections_and_adds_limitation(
    tmp_path: Path, gateway
):
    application = create_app(
        Settings(
            database_url=f"sqlite+aiosqlite:///{(tmp_path / 'today.db').as_posix()}",
            data_dir=tmp_path,
        ),
        gateway=gateway,
        chat_model=FailingTopicsModel(),
    )

    async with LifespanManager(application):
        client = await _setup_client(application)
        try:
            application.state.today.set_ai_enabled(True)
            response = await client.get("/api/v1/today")
        finally:
            await client.aclose()

    assert response.status_code == 200
    value = response.json()
    assert value["coverage"]["complete"] is False
    assert any(
        "AI topic generation was unavailable" in limitation
        for limitation in value["coverage"]["limitations"]
    )
    sections = {section["key"]: section["items"] for section in value["sections"]}
    assert sections["important_updates"]


async def test_startup_does_not_activate_ai_when_legacy_consent_has_no_provider(
    tmp_path: Path, gateway
):
    application = create_app(
        Settings(
            database_url=f"sqlite+aiosqlite:///{(tmp_path / 'disabled.db').as_posix()}",
            data_dir=tmp_path,
            ai_embedding_provider="disabled",
        ),
        gateway=gateway,
    )
    await application.state.database.initialize()
    async with application.state.database.sessions() as session:
        session.add(
            AppSetting(
                key="ui",
                value={"ai_enabled": True, "ai_provider": "disabled"},
            )
        )
        await session.commit()

    async with LifespanManager(application):
        assert application.state.chat_models.configured is False
        assert application.state.agent.ai_enabled is False
        assert application.state.today.ai_enabled is False


async def test_settings_persist_and_hot_switch_deepseek_without_returning_key(
    tmp_path: Path, gateway
):
    application = create_app(
        Settings(
            database_url=f"sqlite+aiosqlite:///{(tmp_path / 'settings.db').as_posix()}",
            data_dir=tmp_path,
            ai_embedding_provider="disabled",
        ),
        gateway=gateway,
    )
    validations: list[tuple[str, str]] = []

    async def validate(api_key: str, model: str) -> None:
        validations.append((api_key, model))

    application.state.chat_models.validate_deepseek = validate
    async with LifespanManager(application):
        client = await _setup_client(application)
        try:
            configured = await client.patch(
                "/api/v1/settings",
                json={
                    "ai_provider": "deepseek",
                    "ai_model": "deepseek-v4-flash",
                    "ai_api_key": "secret-key",
                },
            )
            assert configured.status_code == 200, configured.text
            configured_value = configured.json()
            assert configured_value["ai_configured"] is True
            assert configured_value["ai_api_key_configured"] is True
            assert configured_value["ai_enabled"] is False
            assert "secret-key" not in configured.text
            assert validations == [("secret-key", "deepseek-v4-flash")]

            enabled = await client.patch(
                "/api/v1/settings", json={"ai_enabled": True}
            )
            assert enabled.status_code == 200, enabled.text
            assert enabled.json()["ai_enabled"] is True
            assert application.state.agent.ai_enabled is True
            assert application.state.today.ai_enabled is True

            cleared = await client.patch(
                "/api/v1/settings", json={"clear_ai_api_key": True}
            )
            assert cleared.status_code == 200, cleared.text
            assert cleared.json()["ai_provider"] == "disabled"
            assert cleared.json()["ai_configured"] is False
            assert cleared.json()["ai_api_key_configured"] is False
            assert cleared.json()["ai_enabled"] is False
        finally:
            await client.aclose()

    async with application.state.database.sessions() as session:
        assert await session.get(AppSetting, "ai.deepseek") is None


async def test_saved_deepseek_configuration_serves_ask_without_restart(
    tmp_path: Path, gateway
):
    requests: list[httpx.Request] = []
    last_evidence_id: str | None = None

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal last_evidence_id
        requests.append(request)
        if request.url.path == "/models":
            return httpx.Response(
                200,
                json={"data": [{"id": "deepseek-v4-flash"}]},
            )
        body = json.loads(request.content)
        system = body["messages"][0]["content"]
        if body.get("tools"):
            if any(message.get("role") == "tool" for message in body["messages"]):
                message = {
                    "content": "已有足够证据，开始回答。",
                    "reasoning_content": "private-agent-reasoning",
                }
            else:
                message = {
                    "content": "先查询相关消息。",
                    "reasoning_content": "private-agent-reasoning",
                    "tool_calls": [
                        {
                            "id": "call-hot-switch",
                            "type": "function",
                            "function": {
                                    "name": "get_msg",
                                "arguments": json.dumps(
                                    {
                                        "operation": "search",
                                        "query": "alpha",
                                        "chat_id": 1,
                                        "limit": 3,
                                    }
                                ),
                            },
                        }
                    ],
                }
            return httpx.Response(
                200,
                json={"choices": [{"message": message, "finish_reason": "stop"}]},
            )
        if '"findings"' in system:
            evidence_id = re.search(
                r"message:\d+", body["messages"][1]["content"]
            )
            assert evidence_id is not None
            last_evidence_id = evidence_id.group(0)
            content = {
                "findings": [
                    {
                        "text": "hot-switch finding",
                        "evidence_ids": [last_evidence_id],
                    }
                ]
            }
        elif "只把给定的已验证 claims" in system:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    "DeepSeek hot-switch answer "
                                    "[[claim:claim-hot-switch]]"
                                )
                            },
                            "finish_reason": "stop",
                        }
                    ]
                },
            )
        else:
            assert last_evidence_id is not None
            content = {
                "answer": "DeepSeek hot-switch answer",
                "claims": [
                    {
                        "id": "claim-hot-switch",
                        "text": "DeepSeek was used immediately",
                        "evidence_ids": [last_evidence_id],
                    }
                ],
            }
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(content)}}]},
        )

    application = create_app(
        Settings(
            database_url=f"sqlite+aiosqlite:///{(tmp_path / 'hot-switch.db').as_posix()}",
            data_dir=tmp_path,
            ai_embedding_provider="disabled",
        ),
        gateway=gateway,
    )
    manager = application.state.chat_models
    manager._deepseek_transport = httpx.MockTransport(handler)

    async with LifespanManager(application):
        client = await _setup_client(application)
        try:
            configured = await client.patch(
                "/api/v1/settings",
                json={
                    "ai_provider": "deepseek",
                    "ai_model": "deepseek-v4-flash",
                    "ai_api_key": "test-key",
                },
            )
            assert configured.status_code == 200, configured.text
            enabled = await client.patch(
                "/api/v1/settings", json={"ai_enabled": True}
            )
            assert enabled.status_code == 200, enabled.text

            agent_session = (await client.post("/api/v1/agent/sessions", json={})).json()
            created = await client.post(
                f"/api/v1/agent/sessions/{agent_session['id']}/turns",
                json={
                    "question": "alpha",
                    "chat_id": 1,
                    "max_scan_messages": 3,
                    "llm_batch_messages": 2,
                },
            )
            assert created.status_code == 202, created.text
            result = await _wait_ask(client, created.json()["id"])
        finally:
            await client.aclose()

    assert result["answer"]["answer"] == "DeepSeek hot-switch answer"
    assert application.state.agent.models is manager
    assert application.state.today.models is manager
    assert any(request.url.path == "/models" for request in requests)
    assert any(request.url.path == "/chat/completions" for request in requests)
    serialized = json.dumps(result, ensure_ascii=False)
    assert "private-agent-reasoning" not in serialized
