from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .ai import (
    ChatModelManager,
    DeterministicChatModel,
    DeepSeekChatModel,
    EmbeddingModel,
    ChatModel,
    FastEmbedModel,
    OllamaChatModel,
    OpenAICompatibleChatModel,
    OpenAICompatibleEmbeddingModel,
)
from .api import router
from .config import Settings, get_settings
from .database import Database, ensure_data_dirs
from .events import EventBroker
from .jobs import DurableJobRunner
from .models import AppSetting
from .services import AskOrchestrator, FederatedSearchService, TelegramSyncService, TodayService
from .semantic import SemanticIndexService
from .telegram import OfflineTelegramGateway, TelegramGateway, TelethonActor


def create_app(
    settings: Settings | None = None,
    *,
    gateway: TelegramGateway | None = None,
    embedding_model: EmbeddingModel | None = None,
    chat_model: ChatModel | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    ensure_data_dirs(settings.resolved_database_url, settings.attachment_dir)
    database = Database(settings.resolved_database_url)
    gateway = gateway or _gateway(settings)
    events = EventBroker()
    embedding_model = embedding_model or _embedding_model(settings)
    semantic = SemanticIndexService(database, embedding_model, user_enabled=False)
    sync = TelegramSyncService(database, gateway, events, semantic)
    search = FederatedSearchService(database, gateway, events, settings)
    injected_chat_model = chat_model is not None
    initial_chat_model = chat_model or _chat_model(settings)
    initial_model_name = settings.ai_chat_model
    if settings.ai_provider == "deepseek" and not initial_model_name:
        initial_model_name = DeepSeekChatModel.DEFAULT_MODEL
    chat_models = ChatModelManager(
        initial_chat_model,
        provider="injected" if injected_chat_model else settings.ai_provider,
        model_name=(
            type(initial_chat_model).__name__
            if injected_chat_model
            else initial_model_name
        ),
        configured=(
            True
            if injected_chat_model
            else not isinstance(initial_chat_model, DeterministicChatModel)
        ),
        base_url=settings.ai_base_url,
    )
    ask = AskOrchestrator(
        database,
        gateway,
        events,
        settings,
        chat_models,
        semantic,
        sync,
    )
    today = TodayService(
        database,
        gateway,
        chat_models,
        semantic,
        ai_enabled=False,
    )
    jobs = DurableJobRunner(database)
    jobs.register("semantic_rebuild_all", lambda _payload: semantic.rebuild_all())

    async def refresh_dialog_catalog_job(payload: dict[str, object]) -> None:
        await sync.refresh_dialog_catalog(limit=int(payload.get("limit", 5000)))

    jobs.register("dialog_catalog_refresh", refresh_dialog_catalog_job)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await database.initialize()
        async with database.sessions() as session:
            stored = await session.get(AppSetting, "ui")
            ui = dict(stored.value or {}) if stored else {}
            ai_enabled = bool(ui.get("ai_enabled", False))
            deepseek_secret = await session.get(AppSetting, "ai.deepseek")
        if not injected_chat_model:
            provider = str(ui.get("ai_provider", settings.ai_provider))
            model_name = ui.get("ai_model", settings.ai_chat_model)
            api_key = (
                settings.ai_api_key
                if provider == "openai-compatible"
                and settings.ai_provider == "openai-compatible"
                else None
            )
            if provider == "deepseek":
                stored_deepseek_key = (
                    str((deepseek_secret.value or {}).get("api_key") or "")
                    if deepseek_secret
                    else ""
                )
                environment_deepseek_key = (
                    settings.ai_api_key if settings.ai_provider == "deepseek" else None
                )
                api_key = stored_deepseek_key or environment_deepseek_key
            chat_models.configure(
                provider,
                str(model_name) if model_name else None,
                api_key,
                base_url=settings.ai_base_url,
            )
        effective_ai_enabled = ai_enabled and chat_models.configured
        semantic.set_enabled(ai_enabled)
        ask.set_ai_enabled(effective_ai_enabled)
        today.set_ai_enabled(effective_ai_enabled)
        await jobs.start()
        # Existing caches can be large and FastEmbed may need a cold model load. Keep
        # startup responsive and make the idempotent rebuild crash-recoverable instead
        # of blocking all cache/FTS endpoints.
        if semantic.enabled:
            await jobs.enqueue(
                "semantic_rebuild_all",
                {},
                job_id=f"semantic-rebuild:{semantic.model_name or 'disabled'}",
                rerun_complete=True,
            )
        await search.recover()
        await ask.recover()
        try:
            await sync.start()
            status = await gateway.status()
            if status.authorized:
                await jobs.enqueue(
                    "dialog_catalog_refresh",
                    {"limit": 5000},
                    job_id="dialog-catalog:default",
                    rerun_complete=True,
                )
        except Exception as exc:
            # Cache browsing/search remains available while Telegram is offline.
            import traceback
            traceback.print_exc()
            app.state.sync_start_error = type(exc).__name__
        yield
        await search.stop()
        await ask.stop()
        await jobs.stop()
        await sync.stop()
        await database.close()

    app = FastAPI(
        title="Relora API",
        version="0.1.0",
        description="Local-first read-only Telegram workspace",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.database = database
    app.state.gateway = gateway
    app.state.events = events
    app.state.semantic = semantic
    app.state.sync = sync
    app.state.search = search
    app.state.chat_models = chat_models
    app.state.settings_update_lock = asyncio.Lock()
    app.state.ask = ask
    app.state.today = today
    app.state.jobs = jobs
    app.state.sync_start_error = None
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[settings.frontend_origin],
        allow_credentials=True,
        allow_methods=["GET", "POST", "DELETE", "PATCH"],
        allow_headers=["Content-Type", "X-CSRF-Token"],
    )
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=["localhost", "127.0.0.1", "[::1]", "::1", "testclient", "testserver"],
    )
    app.include_router(router)
    return app


def _gateway(settings: Settings) -> TelegramGateway:
    if not settings.telegram_api_id or not settings.telegram_api_hash:
        return OfflineTelegramGateway()
    return TelethonActor(
        settings.telegram_api_id,
        settings.telegram_api_hash,
        settings.telegram_session_path,
    )


def _chat_model(settings: Settings):  # type: ignore[no-untyped-def]
    if settings.ai_provider == "deepseek" and settings.ai_api_key:
        return DeepSeekChatModel(
            settings.ai_api_key,
            settings.ai_chat_model or DeepSeekChatModel.DEFAULT_MODEL,
        )
    if settings.ai_provider == "ollama" and settings.ai_base_url and settings.ai_chat_model:
        return OllamaChatModel(settings.ai_base_url, settings.ai_chat_model)
    if (
        settings.ai_provider == "openai-compatible"
        and settings.ai_base_url
        and settings.ai_chat_model
    ):
        return OpenAICompatibleChatModel(
            settings.ai_base_url, settings.ai_chat_model, settings.ai_api_key
        )
    return DeterministicChatModel()


def _embedding_model(settings: Settings) -> EmbeddingModel | None:
    provider = settings.ai_embedding_provider
    if provider == "disabled" or not settings.ai_embedding_model:
        return None
    if provider in {"ollama", "openai-compatible"} and settings.ai_base_url:
        base_url = settings.ai_base_url.rstrip("/")
        api_key = settings.ai_api_key
        if provider == "ollama":
            if not base_url.endswith("/v1"):
                base_url += "/v1"
            api_key = api_key or "ollama"
        return OpenAICompatibleEmbeddingModel(
            base_url,
            settings.ai_embedding_model,
            api_key,
            dimensions=384,
        )
    # Chat and embedding providers are intentionally independent: cloud chat can use
    # a local FastEmbed index and vice versa.
    return FastEmbedModel(settings.ai_embedding_model)


app = create_app()
