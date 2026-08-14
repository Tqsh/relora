from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from relora.ai import AiMessage, AiProviderError
from relora.app import create_app
from relora.config import Settings
from relora.database import Database
from relora.models import (
    AskBatch,
    AskRun,
    AppSetting,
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
from relora.telegram import OfflineTelegramGateway, TelegramDialog, TelegramMessage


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


async def test_legacy_search_and_ask_endpoints_are_removed(authed_client):
    client, _ = authed_client
    assert (await client.post("/api/v1/search/runs", json={"query": "alpha"})).status_code == 404
    assert (await client.post("/api/v1/ask/runs", json={"question": "alpha"})).status_code == 404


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


async def test_deepseek_key_is_write_only_verified_and_requires_two_step_enable(
    app, authed_client, monkeypatch
):
    client, _ = authed_client
    manager = app.state.chat_models
    validated: list[tuple[str, str]] = []

    async def validate(api_key: str, model: str) -> None:
        validated.append((api_key, model))

    monkeypatch.setattr(manager, "validate_deepseek", validate)
    secret = "sk-deepseek-new-secret"

    one_step = await client.patch(
        "/api/v1/settings",
        json={"ai_provider": "deepseek", "ai_api_key": secret, "ai_enabled": True},
    )
    assert one_step.status_code == 422
    assert secret not in one_step.text
    assert validated == []
    async with app.state.database.sessions() as session:
        assert await session.get(AppSetting, "ai.deepseek") is None

    saved = await client.patch(
        "/api/v1/settings",
        json={"ai_provider": "deepseek", "ai_api_key": secret},
    )
    assert saved.status_code == 200, saved.text
    value = saved.json()
    assert value["ai_provider"] == "deepseek"
    assert value["ai_model"] == "deepseek-v4-flash"
    assert value["ai_configured"] is True
    assert value["ai_api_key_configured"] is True
    assert value["ai_enabled"] is False
    assert value["ai"]["configured"] is True
    assert value["ai"]["enabled"] is False
    assert "ai_api_key" not in value
    assert secret not in saved.text
    assert validated == [(secret, "deepseek-v4-flash")]
    async with app.state.database.sessions() as session:
        secret_row = await session.get(AppSetting, "ai.deepseek")
        assert secret_row is not None
        assert secret_row.secret is True
        assert secret_row.value == {"api_key": secret}

    enabled = await client.patch("/api/v1/settings", json={"ai_enabled": True})
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["ai_enabled"] is True
    assert enabled.json()["ai"]["enabled"] is True
    assert app.state.agent.ai_enabled is True
    assert app.state.today.ai_enabled is True

    replacement = "sk-deepseek-replacement"
    replaced = await client.patch(
        "/api/v1/settings",
        json={"ai_api_key": replacement, "ai_enabled": False},
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["ai_enabled"] is False
    assert replacement not in replaced.text
    assert validated[-1] == (replacement, "deepseek-v4-flash")
    async with app.state.database.sessions() as session:
        secret_row = await session.get(AppSetting, "ai.deepseek")
        assert secret_row is not None and secret_row.value == {"api_key": replacement}

    blank_key = await client.patch(
        "/api/v1/settings", json={"theme": "dark", "ai_api_key": "   "}
    )
    assert blank_key.status_code == 200, blank_key.text
    assert blank_key.json()["ai_api_key_configured"] is True
    async with app.state.database.sessions() as session:
        secret_row = await session.get(AppSetting, "ai.deepseek")
        assert secret_row is not None and secret_row.value == {"api_key": replacement}

    cleared = await client.patch(
        "/api/v1/settings", json={"clear_ai_api_key": True}
    )
    assert cleared.status_code == 200, cleared.text
    value = cleared.json()
    assert value["ai_provider"] == "disabled"
    assert value["ai_enabled"] is False
    assert value["ai_configured"] is False
    assert value["ai_api_key_configured"] is False
    assert value["ai"]["enabled"] is False
    assert secret not in cleared.text
    assert manager.provider == "disabled"
    assert app.state.agent.ai_enabled is False
    assert app.state.today.ai_enabled is False
    async with app.state.database.sessions() as session:
        assert await session.get(AppSetting, "ai.deepseek") is None
        ui = await session.get(AppSetting, "ui")
        assert ui is not None
        assert ui.value["ai_provider"] == "disabled"
        assert ui.value["ai_enabled"] is False


async def test_deepseek_validation_failure_preserves_database_and_runtime_atomically(
    app, authed_client, monkeypatch
):
    client, _ = authed_client
    manager = app.state.chat_models
    accepted = "sk-deepseek-accepted"
    rejected = "sk-deepseek-rejected"

    async def validate(api_key: str, _model: str) -> None:
        if api_key == rejected:
            raise AiProviderError(
                "authentication_failed", "DeepSeek API key was rejected"
            )

    monkeypatch.setattr(manager, "validate_deepseek", validate)
    configured = await client.patch(
        "/api/v1/settings",
        json={"ai_provider": "deepseek", "ai_api_key": accepted},
    )
    assert configured.status_code == 200, configured.text
    before = manager.snapshot()

    failed = await client.patch(
        "/api/v1/settings",
        json={
            "ai_api_key": rejected,
            "ai_model": "deepseek-v4-pro",
        },
    )
    assert failed.status_code == 401
    assert rejected not in failed.text
    assert manager.snapshot() is before
    async with app.state.database.sessions() as session:
        secret_row = await session.get(AppSetting, "ai.deepseek")
        ui = await session.get(AppSetting, "ui")
        assert secret_row is not None and secret_row.value == {"api_key": accepted}
        assert ui is not None and ui.value["ai_model"] == "deepseek-v4-flash"

    current = await client.get("/api/v1/settings")
    assert current.status_code == 200
    assert current.json()["ai_model"] == "deepseek-v4-flash"
    assert current.json()["ai_api_key_configured"] is True
    assert accepted not in current.text
    assert rejected not in current.text


async def test_enabling_ai_without_a_configured_chat_provider_is_rejected(
    app, authed_client
):
    client, _ = authed_client
    app.state.chat_models.configure("disabled")
    app.state.agent.set_ai_enabled(False)
    app.state.today.set_ai_enabled(False)
    response = await client.patch("/api/v1/settings", json={"ai_enabled": True})
    assert response.status_code == 422, response.text
    assert app.state.chat_models.configured is False
    assert app.state.agent.ai_enabled is False
    async with app.state.database.sessions() as session:
        ui = await session.get(AppSetting, "ui")
        assert ui is None or ui.value.get("ai_enabled") is not True


async def test_deepseek_configuration_is_restored_from_database_after_restart(
    app, authed_client, monkeypatch
):
    client, _ = authed_client

    async def validate(_api_key: str, _model: str) -> None:
        return None

    monkeypatch.setattr(app.state.chat_models, "validate_deepseek", validate)
    secret = "sk-deepseek-restart"
    saved = await client.patch(
        "/api/v1/settings",
        json={"ai_provider": "deepseek", "ai_api_key": secret},
    )
    assert saved.status_code == 200, saved.text

    restarted = create_app(app.state.settings, gateway=OfflineTelegramGateway())
    async with LifespanManager(restarted):
        runtime = restarted.state.chat_models.snapshot()
        assert runtime.provider == "deepseek"
        assert runtime.model_name == "deepseek-v4-flash"
        assert runtime.configured is True
        assert restarted.state.agent.ai_enabled is False
        assert restarted.state.today.ai_enabled is False


async def test_settings_secret_write_requires_csrf(app, authed_client):
    client, _ = authed_client
    del client.headers["X-CSRF-Token"]
    secret = "sk-deepseek-no-csrf"
    response = await client.patch(
        "/api/v1/settings",
        json={"ai_provider": "deepseek", "ai_api_key": secret},
    )
    assert response.status_code == 403
    assert secret not in response.text
    async with app.state.database.sessions() as session:
        assert await session.get(AppSetting, "ai.deepseek") is None


async def test_switching_enabled_provider_to_deepseek_requires_fresh_consent(
    app, authed_client, monkeypatch
):
    client, _ = authed_client
    manager = app.state.chat_models
    manager.configure("ollama", "qwen3:8b", base_url="http://127.0.0.1:11434/v1")
    app.state.agent.set_ai_enabled(True)
    app.state.today.set_ai_enabled(True)
    async with app.state.database.sessions() as session:
        session.add(
            AppSetting(
                key="ui",
                value={
                    "ai_provider": "ollama",
                    "ai_model": "qwen3:8b",
                    "ai_enabled": True,
                },
            )
        )
        await session.commit()

    async def validate(_api_key: str, _model: str) -> None:
        return None

    monkeypatch.setattr(manager, "validate_deepseek", validate)
    response = await client.patch(
        "/api/v1/settings",
        json={"ai_provider": "deepseek", "ai_api_key": "sk-deepseek-switch"},
    )
    assert response.status_code == 200, response.text
    value = response.json()
    assert value["ai_provider"] == "deepseek"
    assert value["ai_configured"] is True
    assert value["ai_enabled"] is False
    assert value["ai"]["enabled"] is False
    assert app.state.agent.ai_enabled is False
    assert app.state.today.ai_enabled is False


async def test_switching_to_stored_deepseek_key_always_requires_fresh_consent(
    app, authed_client, monkeypatch
):
    client, _ = authed_client
    manager = app.state.chat_models
    manager.configure("ollama", "qwen3:8b", base_url="http://127.0.0.1:11434/v1")
    app.state.agent.set_ai_enabled(True)
    app.state.today.set_ai_enabled(True)
    stored_key = "sk-deepseek-already-stored"
    async with app.state.database.sessions() as session:
        session.add_all(
            [
                AppSetting(
                    key="ui",
                    value={
                        "ai_provider": "ollama",
                        "ai_model": "qwen3:8b",
                        "ai_enabled": True,
                    },
                ),
                AppSetting(
                    key="ai.deepseek",
                    value={"api_key": stored_key},
                    secret=True,
                ),
            ]
        )
        await session.commit()

    validated: list[tuple[str, str]] = []

    async def validate(api_key: str, model: str) -> None:
        validated.append((api_key, model))

    monkeypatch.setattr(manager, "validate_deepseek", validate)

    rejected = await client.patch(
        "/api/v1/settings",
        json={"ai_provider": "deepseek", "ai_enabled": True},
    )
    assert rejected.status_code == 422
    assert stored_key not in rejected.text
    assert validated == []
    assert manager.provider == "ollama"
    async with app.state.database.sessions() as session:
        ui = await session.get(AppSetting, "ui")
        assert ui is not None
        assert ui.value["ai_provider"] == "ollama"
        assert ui.value["ai_enabled"] is True

    switched = await client.patch(
        "/api/v1/settings",
        json={"ai_provider": "deepseek"},
    )
    assert switched.status_code == 200, switched.text
    value = switched.json()
    assert value["ai_provider"] == "deepseek"
    assert value["ai_model"] == "deepseek-v4-flash"
    assert value["ai_configured"] is True
    assert value["ai_enabled"] is False
    assert value["ai"]["enabled"] is False
    assert stored_key not in switched.text
    assert validated == [(stored_key, "deepseek-v4-flash")]
    assert app.state.agent.ai_enabled is False
    assert app.state.today.ai_enabled is False


async def test_settings_commit_failure_rolls_back_without_leaking_or_switching_runtime(
    app, authed_client, monkeypatch, caplog
):
    client, _ = authed_client
    manager = app.state.chat_models
    original_key = "sk-deepseek-committed"
    replacement_key = "sk-deepseek-must-not-leak"

    async def validate(_api_key: str, _model: str) -> None:
        return None

    monkeypatch.setattr(manager, "validate_deepseek", validate)
    configured = await client.patch(
        "/api/v1/settings",
        json={"ai_provider": "deepseek", "ai_api_key": original_key},
    )
    assert configured.status_code == 200, configured.text
    before = manager.snapshot()
    caplog.clear()

    async def fail_commit(_session: AsyncSession) -> None:
        raise SQLAlchemyError(f"database rejected secret {replacement_key}")

    monkeypatch.setattr(AsyncSession, "commit", fail_commit)
    failed = await client.patch(
        "/api/v1/settings",
        json={
            "ai_api_key": replacement_key,
            "ai_model": "deepseek-v4-pro",
        },
    )
    assert failed.status_code == 500
    assert failed.json() == {"detail": "Failed to save settings"}
    assert original_key not in failed.text
    assert replacement_key not in failed.text
    assert all(
        original_key not in record.getMessage()
        and replacement_key not in record.getMessage()
        for record in caplog.records
    )
    assert manager.snapshot() is before

    async with app.state.database.sessions() as session:
        secret_row = await session.get(AppSetting, "ai.deepseek")
        ui = await session.get(AppSetting, "ui")
        assert secret_row is not None
        assert secret_row.value == {"api_key": original_key}
        assert ui is not None
        assert ui.value["ai_provider"] == "deepseek"
        assert ui.value["ai_model"] == "deepseek-v4-flash"


async def test_semantic_enqueue_failure_does_not_mask_committed_settings(
    app, authed_client, monkeypatch, caplog
):
    client, _ = authed_client
    manager = app.state.chat_models
    original_key = "sk-deepseek-before-enqueue-failure"
    replacement_key = "sk-deepseek-after-enqueue-failure"

    async def validate(_api_key: str, _model: str) -> None:
        return None

    monkeypatch.setattr(manager, "validate_deepseek", validate)
    configured = await client.patch(
        "/api/v1/settings",
        json={"ai_provider": "deepseek", "ai_api_key": original_key},
    )
    assert configured.status_code == 200, configured.text
    previous_runtime = manager.snapshot()
    reconfigured = await client.patch(
        "/api/v1/settings",
        json={
            "ai_api_key": replacement_key,
            "ai_model": "deepseek-v4-pro",
        },
    )
    assert reconfigured.status_code == 200, reconfigured.text
    assert reconfigured.json()["ai_enabled"] is False
    configured_runtime = manager.snapshot()
    assert configured_runtime is not previous_runtime
    enqueue_calls: list[str] = []

    async def fail_enqueue(kind: str, *_args, **_kwargs) -> str:
        enqueue_calls.append(kind)
        raise RuntimeError(f"queue failed for {replacement_key}")

    monkeypatch.setattr(app.state.jobs, "enqueue", fail_enqueue)
    caplog.clear()
    saved = await client.patch(
        "/api/v1/settings",
        json={"ai_enabled": True},
    )

    assert saved.status_code == 200, saved.text
    value = saved.json()
    assert value["ai_provider"] == "deepseek"
    assert value["ai_model"] == "deepseek-v4-pro"
    assert value["ai_enabled"] is True
    assert value["ai_configured"] is True
    assert value["ai_api_key_configured"] is True
    assert replacement_key not in saved.text
    assert enqueue_calls == ["semantic_rebuild_all"]
    assert all(replacement_key not in record.getMessage() for record in caplog.records)

    runtime = manager.snapshot()
    assert runtime is configured_runtime
    assert runtime.provider == "deepseek"
    assert runtime.model_name == "deepseek-v4-pro"
    assert runtime.configured is True
    assert runtime.model.api_key == replacement_key
    assert app.state.agent.ai_enabled is True
    assert app.state.today.ai_enabled is True

    async with app.state.database.sessions() as session:
        secret_row = await session.get(AppSetting, "ai.deepseek")
        ui = await session.get(AppSetting, "ui")
        assert secret_row is not None
        assert secret_row.value == {"api_key": replacement_key}
        assert ui is not None
        assert ui.value["ai_provider"] == "deepseek"
        assert ui.value["ai_model"] == "deepseek-v4-pro"
        assert ui.value["ai_enabled"] is True

    current = await client.get("/api/v1/settings")
    assert current.status_code == 200, current.text
    assert current.json()["ai_provider"] == "deepseek"
    assert current.json()["ai_model"] == "deepseek-v4-pro"
    assert current.json()["ai_enabled"] is True
    assert current.json()["ai_api_key_configured"] is True
    assert replacement_key not in current.text


async def test_concurrent_settings_updates_serialize_validation_commit_and_runtime(
    app, authed_client, monkeypatch
):
    client, _ = authed_client
    manager = app.state.chat_models
    first_key = "sk-deepseek-concurrent-a"
    second_key = "sk-deepseek-concurrent-b"
    first_validation_started = asyncio.Event()
    release_first_validation = asyncio.Event()
    second_validation_started = asyncio.Event()
    validation_order: list[str] = []

    async def validate(api_key: str, _model: str) -> None:
        validation_order.append(api_key)
        if api_key == first_key:
            first_validation_started.set()
            await release_first_validation.wait()
        elif api_key == second_key:
            second_validation_started.set()

    monkeypatch.setattr(manager, "validate_deepseek", validate)
    first_task = asyncio.create_task(
        client.patch(
            "/api/v1/settings",
            json={
                "ai_provider": "deepseek",
                "ai_model": "deepseek-v4-flash",
                "ai_api_key": first_key,
            },
        )
    )
    await asyncio.wait_for(first_validation_started.wait(), timeout=1)
    second_task = asyncio.create_task(
        client.patch(
            "/api/v1/settings",
            json={
                "ai_provider": "deepseek",
                "ai_model": "deepseek-v4-pro",
                "ai_api_key": second_key,
            },
        )
    )

    # Give the second request time to authenticate and queue on the application lock.
    # Its provider validation must not overlap the first request's validation.
    await asyncio.sleep(0.05)
    second_was_serialized = not second_validation_started.is_set()
    release_first_validation.set()
    first, second = await asyncio.gather(first_task, second_task)

    assert second_was_serialized
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert validation_order == [first_key, second_key]
    assert first_key not in first.text
    assert second_key not in second.text

    async with app.state.database.sessions() as session:
        secret_row = await session.get(AppSetting, "ai.deepseek")
        ui = await session.get(AppSetting, "ui")
        assert secret_row is not None
        assert secret_row.value == {"api_key": second_key}
        assert ui is not None
        assert ui.value["ai_provider"] == "deepseek"
        assert ui.value["ai_model"] == "deepseek-v4-pro"
        assert ui.value["ai_enabled"] is False

    runtime = manager.snapshot()
    assert runtime.provider == "deepseek"
    assert runtime.model_name == "deepseek-v4-pro"
    assert runtime.configured is True
    assert app.state.agent.ai_enabled is False
    assert app.state.today.ai_enabled is False

    current = await client.get("/api/v1/settings")
    assert current.status_code == 200
    assert current.json()["ai_provider"] == "deepseek"
    assert current.json()["ai_model"] == "deepseek-v4-pro"
    assert current.json()["ai_configured"] is True
    assert current.json()["ai_enabled"] is False
    assert current.json()["ai_api_key_configured"] is True
    assert first_key not in current.text
    assert second_key not in current.text


async def test_environment_deepseek_key_is_reported_when_another_provider_is_active(
    app, authed_client
):
    client, _ = authed_client
    app.state.settings.ai_provider = "deepseek"
    app.state.settings.ai_api_key = "sk-deepseek-from-env"
    app.state.chat_models.configure("disabled")
    response = await client.get("/api/v1/settings")
    assert response.status_code == 200
    assert response.json()["ai_api_key_configured"] is True
    assert "sk-deepseek-from-env" not in response.text


async def test_cross_provider_environment_key_never_reaches_deepseek_validation(
    tmp_path, monkeypatch
):
    url = f"sqlite+aiosqlite:///{(tmp_path / 'cross-provider-patch.db').as_posix()}"
    application = create_app(
        Settings(
            database_url=url,
            data_dir=tmp_path,
            ai_provider="openai-compatible",
            ai_base_url="https://example.invalid/v1",
            ai_api_key="sk-openai-must-not-reach-deepseek",
            ai_chat_model="third-party-model",
        ),
        gateway=OfflineTelegramGateway(),
    )
    async with LifespanManager(application):
        async with AsyncClient(
            transport=ASGITransport(app=application), base_url="http://testclient"
        ) as client:
            setup = await client.post(
                "/api/v1/setup/admin", json={"password": "correct horse battery"}
            )
            client.headers["X-CSRF-Token"] = setup.json()["csrf_token"]
            validated: list[str] = []

            async def validate(api_key: str, _model: str) -> None:
                validated.append(api_key)

            monkeypatch.setattr(
                application.state.chat_models, "validate_deepseek", validate
            )
            response = await client.patch(
                "/api/v1/settings", json={"ai_provider": "deepseek"}
            )
            assert response.status_code == 422
            assert response.json()["detail"] == "A DeepSeek API key is required"
            assert validated == []
            assert "sk-openai-must-not-reach-deepseek" not in response.text
            assert application.state.chat_models.provider == "openai-compatible"


async def test_startup_never_uses_cross_provider_environment_key_for_deepseek(
    tmp_path
):
    url = f"sqlite+aiosqlite:///{(tmp_path / 'cross-provider-startup.db').as_posix()}"
    database = Database(url)
    await database.initialize()
    async with database.sessions() as session:
        session.add(
            AppSetting(
                key="ui",
                value={
                    "ai_provider": "deepseek",
                    "ai_model": "deepseek-v4-flash",
                    "ai_enabled": True,
                },
            )
        )
        await session.commit()
    await database.close()

    cross_provider_key = "sk-openai-must-not-construct-deepseek"
    application = create_app(
        Settings(
            database_url=url,
            data_dir=tmp_path,
            ai_provider="openai-compatible",
            ai_base_url="https://example.invalid/v1",
            ai_api_key=cross_provider_key,
            ai_chat_model="third-party-model",
        ),
        gateway=OfflineTelegramGateway(),
    )
    async with LifespanManager(application):
        runtime = application.state.chat_models.snapshot()
        assert runtime.provider == "deepseek"
        assert runtime.model_name == "deepseek-v4-flash"
        assert runtime.configured is False
        assert getattr(runtime.model, "api_key", None) is None
        assert application.state.agent.ai_enabled is False
        assert application.state.today.ai_enabled is False


async def test_environment_deepseek_key_never_reaches_openai_compatible_runtime(
    tmp_path
):
    url = f"sqlite+aiosqlite:///{(tmp_path / 'cross-provider-reverse.db').as_posix()}"
    application = create_app(
        Settings(
            database_url=url,
            data_dir=tmp_path,
            ai_provider="deepseek",
            ai_api_key="sk-deepseek-must-not-reach-third-party",
            ai_chat_model="deepseek-v4-flash",
            ai_base_url="https://example.invalid/v1",
        ),
        gateway=OfflineTelegramGateway(),
    )
    async with LifespanManager(application):
        async with AsyncClient(
            transport=ASGITransport(app=application), base_url="http://testclient"
        ) as client:
            setup = await client.post(
                "/api/v1/setup/admin", json={"password": "correct horse battery"}
            )
            client.headers["X-CSRF-Token"] = setup.json()["csrf_token"]
            response = await client.patch(
                "/api/v1/settings",
                json={
                    "ai_provider": "openai-compatible",
                    "ai_model": "third-party-model",
                    "ai_enabled": False,
                },
            )
            assert response.status_code == 200, response.text
            runtime = application.state.chat_models.snapshot()
            assert runtime.provider == "openai-compatible"
            assert runtime.configured is True
            assert getattr(runtime.model, "api_key", None) is None


async def test_startup_never_uses_deepseek_environment_key_for_openai_compatible(
    tmp_path
):
    url = f"sqlite+aiosqlite:///{(tmp_path / 'cross-provider-reverse-startup.db').as_posix()}"
    database = Database(url)
    await database.initialize()
    async with database.sessions() as session:
        session.add(
            AppSetting(
                key="ui",
                value={
                    "ai_provider": "openai-compatible",
                    "ai_model": "third-party-model",
                    "ai_enabled": True,
                },
            )
        )
        await session.commit()
    await database.close()

    deepseek_key = "sk-deepseek-must-not-reach-third-party-on-startup"
    application = create_app(
        Settings(
            database_url=url,
            data_dir=tmp_path,
            ai_provider="deepseek",
            ai_api_key=deepseek_key,
            ai_chat_model="deepseek-v4-flash",
            ai_base_url="https://example.invalid/v1",
        ),
        gateway=OfflineTelegramGateway(),
    )
    async with LifespanManager(application):
        runtime = application.state.chat_models.snapshot()
        assert runtime.provider == "openai-compatible"
        assert runtime.model_name == "third-party-model"
        assert runtime.configured is True
        assert getattr(runtime.model, "api_key", None) is None
        assert application.state.agent.ai_enabled is True
        assert application.state.today.ai_enabled is True


async def test_replacing_deepseek_key_or_model_requires_fresh_consent(
    app, authed_client, monkeypatch
):
    client, _ = authed_client
    manager = app.state.chat_models

    async def validate(_api_key: str, _model: str) -> None:
        return None

    monkeypatch.setattr(manager, "validate_deepseek", validate)
    configured = await client.patch(
        "/api/v1/settings",
        json={"ai_provider": "deepseek", "ai_api_key": "sk-deepseek-original"},
    )
    assert configured.status_code == 200, configured.text
    enabled = await client.patch("/api/v1/settings", json={"ai_enabled": True})
    assert enabled.status_code == 200, enabled.text

    replaced = await client.patch(
        "/api/v1/settings", json={"ai_api_key": "sk-deepseek-replaced"}
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["ai_enabled"] is False
    assert app.state.agent.ai_enabled is False
    assert app.state.today.ai_enabled is False

    reenabled = await client.patch("/api/v1/settings", json={"ai_enabled": True})
    assert reenabled.status_code == 200, reenabled.text
    model_changed = await client.patch(
        "/api/v1/settings", json={"ai_model": "deepseek-v4-pro"}
    )
    assert model_changed.status_code == 200, model_changed.text
    assert model_changed.json()["ai_model"] == "deepseek-v4-pro"
    assert model_changed.json()["ai_enabled"] is False
    assert app.state.agent.ai_enabled is False
    assert app.state.today.ai_enabled is False


@pytest.mark.skip(
    reason="Today per-dialog history hydration is temporarily disabled (cache-only mode); "
    "re-enable along with the hydrate loop in TodayService._refresh_window"
)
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


@pytest.mark.skip(reason="legacy deterministic Ask fallback was removed; Agent requires native AI")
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
    agent_session = (await client.post("/api/v1/agent/sessions", json={})).json()
    response = await client.post(
        f"/api/v1/agent/sessions/{agent_session['id']}/turns",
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


async def test_setup_status_reports_ai_off_when_stored_consent_has_no_runtime(
    app, authed_client
):
    client, _ = authed_client
    async with app.state.database.sessions() as session:
        row = await session.get(AppSetting, "ui")
        if row is None:
            row = AppSetting(key="ui", value={})
            session.add(row)
        row.value = {**(row.value or {}), "ai_enabled": True, "ai_provider": "disabled"}
        await session.commit()
    app.state.chat_models.configure("disabled")

    setup = await client.get("/api/v1/setup/status")
    settings = await client.get("/api/v1/settings")
    assert setup.status_code == 200
    assert setup.json()["ai_enabled"] is False
    assert settings.json()["ai_enabled"] is False
    assert settings.json()["ai"]["enabled"] is False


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


@pytest.mark.skip(reason="legacy deterministic Ask fallback was removed; Agent requires native AI")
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


@pytest.mark.skip(reason="legacy fixed global Ask retrieval was replaced by get_msg function calls")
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


@pytest.mark.skip(
    reason="Today per-dialog history hydration is temporarily disabled (cache-only mode); "
    "re-enable along with the hydrate loop in TodayService._refresh_window"
)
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


@pytest.mark.skip(
    reason="Today per-dialog history hydration is temporarily disabled (cache-only mode); "
    "re-enable along with the hydrate loop in TodayService._refresh_window"
)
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


@pytest.mark.skip(reason="legacy findings pipeline was removed; Agent stale handling is tested separately")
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
            application.state.agent.set_ai_enabled(True)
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
