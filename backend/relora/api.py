from __future__ import annotations

import asyncio
import base64
import json
import os
import uuid
from dataclasses import asdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from fastapi.responses import FileResponse
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from . import auth
from .ai import AiProviderError, DeepSeekChatModel
from .models import AppSetting, Attachment, Chat, Job, Message, TelegramState
from .repositories import chat_message_page, clear_cache
from .schemas import (
    AgentSessionCreate,
    AgentSessionPatch,
    AgentTurnCreate,
    CacheClearRequest,
    Coverage,
    HydrateRequest,
    LoginRequest,
    MessagePage,
    MessageView,
    SessionView,
    SetupAdminRequest,
    TelegramCodeRequest,
    TelegramPasswordRequest,
    TelegramVerifyRequest,
    UiSettingsPatch,
)
from .services import AgentBusyError, AgentUnavailableError, AiNotEnabledError


router = APIRouter(prefix="/api/v1")

DEEPSEEK_SETTING_KEY = "ai.deepseek"
DEEPSEEK_MODELS = frozenset({"deepseek-v4-flash", "deepseek-v4-pro"})


async def db_session(request: Request):  # type: ignore[no-untyped-def]
    async with request.app.state.database.sessions() as session:
        yield session


Db = Annotated[AsyncSession, Depends(db_session)]


async def current_admin(request: Request, session: Db):
    return await auth.authenticate(request, session)


async def csrf_admin(request: Request, session: Db):
    return await auth.require_csrf(request, session)


@router.get("/health")
async def health(request: Request) -> dict[str, Any]:
    telegram = await request.app.state.gateway.status()
    database = request.app.state.database
    semantic = request.app.state.semantic
    degraded_reasons = list(database.degraded_reasons)
    if semantic.last_error:
        degraded_reasons.append(f"Semantic indexing degraded: {semantic.last_error}")
    if request.app.state.sync_start_error:
        degraded_reasons.append(
            f"Telegram startup degraded: {request.app.state.sync_start_error}"
        )
    return {
        "status": "degraded" if degraded_reasons else "ok",
        "version": request.app.version,
        "telegram": {
            "configured": telegram.configured,
            "connected": telegram.connected,
            "authorized": telegram.authorized,
        },
        "capabilities": {
            "fts": True,
            "fts_tokenizer": database.fts_tokenizer,
            "vector_available": database.vector_available,
            "semantic_enabled": semantic.enabled,
            "semantic_configured": semantic.configured,
            "semantic_available": semantic.available,
            "embedding_model": semantic.model_name,
        },
        "degraded_reasons": degraded_reasons,
    }


@router.get("/setup/status")
async def setup_status(request: Request, session: Db) -> dict[str, Any]:
    configured = await auth.admin_exists(session)
    authenticated = False
    csrf_token = None
    try:
        _admin, admin_session = await auth.authenticate(request, session)
        authenticated = True
        csrf_token = admin_session.csrf_token
    except HTTPException:
        pass
    telegram = await request.app.state.gateway.status()
    stored = await session.get(AppSetting, "ui")
    ai_consent = bool((stored.value or {}).get("ai_enabled", False)) if stored else False
    ai_enabled = ai_consent and request.app.state.chat_models.configured
    return {
        "admin_configured": configured,
        "requires_setup": not configured,
        "setup_required": not configured,
        "authenticated": authenticated,
        "csrf_token": csrf_token,
        "telegram_configured": telegram.configured,
        "telegram_authorized": telegram.authorized,
        "ai_enabled": ai_enabled,
    }


@router.post("/setup/admin", status_code=status.HTTP_201_CREATED)
async def setup_admin(
    payload: SetupAdminRequest,
    request: Request,
    response: Response,
    session: Db,
) -> dict[str, Any]:
    admin = await auth.create_admin(session, payload.username, payload.password, request)
    csrf = await auth.login(
        session,
        request.app.state.settings,
        payload.username,
        payload.password,
        request,
        response,
    )
    return {
        "configured": True,
        "authenticated": True,
        "username": admin.username,
        "csrf_token": csrf,
    }


@router.get("/auth/session", response_model=SessionView)
async def session_status(request: Request, session: Db) -> SessionView:
    try:
        admin, admin_session = await auth.authenticate(request, session)
    except HTTPException:
        return SessionView(authenticated=False)
    return SessionView(
        authenticated=True,
        username=admin.username,
        csrf_token=admin_session.csrf_token,
    )


@router.post("/auth/session", response_model=SessionView)
async def create_session(
    payload: LoginRequest, request: Request, response: Response, session: Db
) -> SessionView:
    csrf = await auth.login(
        session,
        request.app.state.settings,
        payload.username,
        payload.password,
        request,
        response,
    )
    return SessionView(authenticated=True, username=payload.username, csrf_token=csrf)


@router.delete("/auth/session", status_code=status.HTTP_204_NO_CONTENT)
async def delete_session(
    request: Request, response: Response, session: Db, _admin=Depends(csrf_admin)
) -> Response:
    await auth.logout(session, request, response)
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout_alias(
    request: Request, response: Response, session: Db, _admin=Depends(csrf_admin)
) -> Response:
    """UI-friendly alias for deleting the administrator session."""
    await auth.logout(session, request, response)
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.get("/telegram/status")
async def telegram_status(request: Request, _admin=Depends(current_admin)) -> dict[str, Any]:
    return asdict(await request.app.state.gateway.status())


@router.post("/telegram/login/code")
async def telegram_code(
    payload: TelegramCodeRequest, request: Request, _admin=Depends(csrf_admin)
) -> dict[str, Any]:
    try:
        return asdict(await request.app.state.gateway.send_code(payload.phone))
    except Exception as exc:
        raise _telegram_http_error(exc, "Telegram login request failed") from exc


@router.post("/telegram/login/verify")
async def telegram_verify(
    payload: TelegramVerifyRequest, request: Request, _admin=Depends(csrf_admin)
) -> dict[str, Any]:
    try:
        gateway_status = await request.app.state.gateway.verify_code(payload.code)
    except Exception as exc:
        raise _telegram_http_error(exc, "Telegram verification failed") from exc
    if gateway_status.authorized:
        await request.app.state.sync.refresh_dialogs()
        await request.app.state.sync.refresh_contacts()
        await request.app.state.jobs.enqueue(
            "dialog_catalog_refresh",
            {"limit": 5000},
            job_id="dialog-catalog:default",
            rerun_complete=True,
        )
    return asdict(gateway_status)


@router.post("/telegram/login/2fa")
async def telegram_password(
    payload: TelegramPasswordRequest, request: Request, _admin=Depends(csrf_admin)
) -> dict[str, Any]:
    try:
        gateway_status = await request.app.state.gateway.verify_password(payload.password)
    except Exception as exc:
        raise _telegram_http_error(exc, "Telegram 2FA verification failed") from exc
    if gateway_status.authorized:
        await request.app.state.sync.refresh_dialogs()
        await request.app.state.sync.refresh_contacts()
        await request.app.state.jobs.enqueue(
            "dialog_catalog_refresh",
            {"limit": 5000},
            job_id="dialog-catalog:default",
            rerun_complete=True,
        )
    return asdict(gateway_status)


@router.delete("/telegram/session", status_code=status.HTTP_204_NO_CONTENT)
async def telegram_logout(request: Request, _admin=Depends(csrf_admin)) -> Response:
    await request.app.state.gateway.log_out()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/chats")
async def list_chats(
    session: Db,
    _admin=Depends(current_admin),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    activity = func.coalesce(Chat.last_message_at, epoch)
    query = select(Chat).order_by(Chat.pinned.desc(), activity.desc(), Chat.id.asc())
    if cursor is not None:
        try:
            pinned, last_at, cursor_id = _decode_chat_cursor(cursor)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Invalid cursor") from exc
        query = query.where(
            or_(
                Chat.pinned < pinned,
                and_(Chat.pinned == bool(pinned), activity < last_at),
                and_(
                    Chat.pinned == bool(pinned),
                    activity == last_at,
                    Chat.id > cursor_id,
                ),
            )
        )
    chats = list((await session.scalars(query.limit(limit + 1))).all())
    has_more = len(chats) > limit
    chats = chats[:limit]
    return {
        "items": [_chat_view(chat) for chat in chats],
        "next_cursor": _encode_chat_cursor(chats[-1]) if has_more and chats else None,
    }


@router.get("/chats/{chat_id}")
async def get_chat(chat_id: int, session: Db, _admin=Depends(current_admin)) -> dict[str, Any]:
    chat = await session.get(Chat, chat_id)
    if not chat:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Chat not found")
    return _chat_view(chat)


@router.get("/chats/{chat_id}/messages", response_model=MessagePage)
async def get_messages(
    chat_id: int,
    session: Db,
    _admin=Depends(current_admin),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> MessagePage:
    if await session.get(Chat, chat_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Chat not found")
    before = None
    if cursor:
        try:
            before = int(cursor)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Invalid cursor") from exc
    items, next_cursor, coverage = await chat_message_page(
        session, chat_id, before_message_id=before, limit=limit
    )
    return MessagePage(items=items, next_cursor=next_cursor, coverage=coverage)


@router.post("/chats/{chat_id}/hydrate")
async def hydrate_chat(
    chat_id: int,
    payload: HydrateRequest,
    request: Request,
    session: Db,
    _admin=Depends(csrf_admin),
) -> dict[str, Any]:
    try:
        mode = payload.resolved_mode
        before = payload.resolved_before if mode == "before" else None
        around = payload.resolved_around if mode == "context" else None
        if mode == "context" and payload.local_message_id is not None:
            local_message = await session.get(Message, payload.local_message_id)
            if not local_message or local_message.chat_id != chat_id:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Message not found in chat")
            around = local_message.telegram_message_id
        coverage = await request.app.state.sync.hydrate(
            chat_id,
            limit=payload.limit,
            before_message_id=before,
            around_message_id=around,
        )
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except (ConnectionError, PermissionError) as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Telegram history unavailable"
        ) from exc
    async with request.app.state.database.sessions() as hydrated_session:
        if mode == "context" and around is not None:
            context_rows = list(
                (
                    await hydrated_session.execute(
                        select(Message, Chat.title)
                        .join(Chat, Chat.id == Message.chat_id)
                        .where(
                            Message.chat_id == chat_id,
                            Message.telegram_message_id >= around - payload.limit,
                            Message.telegram_message_id <= around + payload.limit,
                        )
                        .order_by(Message.telegram_message_id)
                        .limit(payload.limit)
                    )
                ).all()
            )
            from .repositories import _message_view

            items = [_message_view(message, title) for message, title in context_rows]
            next_cursor = None
        else:
            items, next_cursor, _cached_coverage = await chat_message_page(
                hydrated_session,
                chat_id,
                before_message_id=(before if mode == "before" else None),
                limit=payload.limit,
            )
    next_cursor = coverage.remaining_cursor or next_cursor
    return {
        "items": [item.model_dump(mode="json") for item in items],
        "next_cursor": next_cursor,
        "coverage": coverage.model_dump(mode="json"),
    }


@router.get("/messages/{message_id}/context")
async def message_context(
    message_id: int,
    session: Db,
    _admin=Depends(current_admin),
    radius: int = Query(default=10, ge=1, le=50),
) -> dict[str, Any]:
    target = await session.get(Message, message_id)
    if not target:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Message not found")
    rows = list(
        (
            await session.execute(
                select(Message, Chat.title)
                .join(Chat, Chat.id == Message.chat_id)
                .where(
                    Message.chat_id == target.chat_id,
                    Message.telegram_message_id >= target.telegram_message_id - radius,
                    Message.telegram_message_id <= target.telegram_message_id + radius,
                )
                .order_by(Message.telegram_message_id)
            )
        ).all()
    )
    from .repositories import _message_view
    limitations = []
    if len(rows) <= 1:
        limitations.append(
            "Only isolated cached evidence is available; POST chat hydrate mode=context to fetch Telegram context"
        )
    return {
        "items": [_message_view(message, title) for message, title in rows],
        "coverage": Coverage(
            mode="cached_context",
            # Sparse cached neighbors never prove a continuous Telegram interval.
            complete=False,
            cached_messages=len(rows),
            limitations=limitations or ["Cached context is best-effort and may contain gaps"],
        ).model_dump(mode="json"),
    }


@router.get("/agent/sessions")
async def agent_sessions(
    request: Request,
    include_archived: bool = Query(default=False),
    _admin=Depends(current_admin),
):
    return await request.app.state.agent.list_sessions(
        _admin[0].id, include_archived=include_archived
    )


@router.post("/agent/sessions", status_code=status.HTTP_201_CREATED)
async def create_agent_session(
    payload: AgentSessionCreate, request: Request, _admin=Depends(csrf_admin)
):
    return await request.app.state.agent.create_session(_admin[0].id, payload)


@router.get("/agent/sessions/{session_id}")
async def get_agent_session(
    session_id: str, request: Request, _admin=Depends(current_admin)
):
    try:
        return await request.app.state.agent.get_session(_admin[0].id, session_id)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc


@router.patch("/agent/sessions/{session_id}")
async def patch_agent_session(
    session_id: str,
    payload: AgentSessionPatch,
    request: Request,
    _admin=Depends(csrf_admin),
):
    try:
        return await request.app.state.agent.patch_session(_admin[0].id, session_id, payload)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc


@router.delete("/agent/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_agent_session(
    session_id: str, request: Request, _admin=Depends(csrf_admin)
) -> Response:
    try:
        await request.app.state.agent.delete_session(_admin[0].id, session_id)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/agent/sessions/{session_id}/turns")
async def agent_turns(
    session_id: str,
    request: Request,
    before_turn: int | None = Query(default=None, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
    _admin=Depends(current_admin),
):
    try:
        return await request.app.state.agent.list_turns(
            _admin[0].id, session_id, before_turn=before_turn, limit=limit
        )
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc


@router.post("/agent/sessions/{session_id}/turns", status_code=status.HTTP_202_ACCEPTED)
async def create_agent_turn(
    session_id: str,
    payload: AgentTurnCreate,
    request: Request,
    _admin=Depends(csrf_admin),
):
    try:
        return await request.app.state.agent.create_turn(_admin[0].id, session_id, payload)
    except AiNotEnabledError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, {"code": "AI_NOT_ENABLED", "message": str(exc)}
        ) from exc
    except AgentBusyError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, {"code": "AGENT_BUSY", "message": str(exc)}
        ) from exc
    except AgentUnavailableError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            {"code": "AGENT_UNAVAILABLE", "message": str(exc)},
        ) from exc
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc


async def _owned_agent_run(request: Request, admin_id: int, run_id: str):
    run = await request.app.state.agent.get(run_id)
    await request.app.state.agent.get_session(admin_id, run.session_id)
    return run


@router.get("/agent/runs/{run_id}")
async def get_agent_run(run_id: str, request: Request, _admin=Depends(current_admin)):
    try:
        return await _owned_agent_run(request, _admin[0].id, run_id)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc


@router.post("/agent/runs/{run_id}/continue", status_code=status.HTTP_202_ACCEPTED)
async def continue_agent_run(run_id: str, request: Request, _admin=Depends(csrf_admin)):
    try:
        await _owned_agent_run(request, _admin[0].id, run_id)
        return await request.app.state.agent.continue_run(run_id)
    except AiNotEnabledError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, {"code": "AI_NOT_ENABLED", "message": str(exc)}
        ) from exc
    except AgentUnavailableError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            {"code": "AGENT_UNAVAILABLE", "message": str(exc)},
        ) from exc
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc


@router.get("/agent/runs/{run_id}/events")
async def agent_events(
    run_id: str,
    request: Request,
    after: int = Query(default=0, ge=0),
    _admin=Depends(current_admin),
):
    try:
        # Resolve the run before returning StreamingResponse so a missing identifier
        # produces a normal 404 instead of an exception after response headers flush.
        await _owned_agent_run(request, _admin[0].id, run_id)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    return StreamingResponse(
        request.app.state.events.subscribe_trace(
            request.app.state.database,
            run_id,
            after=after,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/agent/logs")
async def agent_logs(
    request: Request,
    session_id: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    tool: str | None = None,
    run_status: str | None = Query(default=None, alias="status"),
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    _admin=Depends(current_admin),
):
    return await request.app.state.agent.logs(
        _admin[0].id,
        session_id=session_id,
        provider=provider,
        model=model,
        tool=tool,
        status=run_status,
        start=start,
        end=end,
        limit=limit,
    )


@router.get("/agent/logs/{run_id}")
async def agent_log_detail(
    run_id: str, request: Request, _admin=Depends(current_admin)
):
    try:
        return await request.app.state.agent.log_detail(_admin[0].id, run_id)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc


@router.get("/agent/logs/{run_id}/export")
async def export_agent_log(
    run_id: str, request: Request, _admin=Depends(current_admin)
) -> Response:
    try:
        detail = await request.app.state.agent.log_detail(_admin[0].id, run_id)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    payload = detail.model_dump(mode="json")
    payload["run"]["evidence"] = [
        {
            "kind": item.get("kind"),
            "evidence_ref": item.get("evidence_ref"),
            "deleted": item.get("deleted", False),
            "stale": item.get("stale", False),
        }
        for item in payload["run"].get("evidence", [])
    ]
    payload["run"]["artifacts"] = [
        {key: value for key, value in item.items() if key not in {"text", "about"}}
        for item in payload["run"].get("artifacts", [])
    ]
    return Response(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="agent-{run_id}.json"'},
    )


@router.get("/today")
async def today(
    request: Request,
    _admin=Depends(current_admin),
    day: date | None = Query(default=None),
) -> dict[str, Any]:
    return await request.app.state.today.build(day)


@router.get("/settings")
async def public_settings(request: Request, _admin=Depends(current_admin)) -> dict[str, Any]:
    settings = request.app.state.settings
    async with request.app.state.database.sessions() as session:
        stored = await session.get(AppSetting, "ui")
        ui = dict(stored.value) if stored else {}
        deepseek_secret = await session.get(AppSetting, DEEPSEEK_SETTING_KEY)
    runtime = request.app.state.chat_models.snapshot()
    runtime_provider = runtime.provider
    runtime_model = runtime.model_name
    runtime_configured = runtime.configured
    user_ai_enabled = bool(ui.get("ai_enabled", False))
    effective_ai_enabled = user_ai_enabled and runtime_configured
    deepseek_key_configured = bool(
        deepseek_secret and str((deepseek_secret.value or {}).get("api_key") or "")
    ) or (
        settings.ai_provider == "deepseek" and bool(settings.ai_api_key)
    ) or (runtime_provider == "deepseek" and runtime_configured)
    runtime_api_key_configured = (
        deepseek_key_configured
        if runtime_provider == "deepseek"
        else bool(settings.ai_api_key)
    )
    configured_embedding_provider = ui.get(
        "embedding_provider", settings.ai_embedding_provider
    )
    configured_embedding_model = ui.get(
        "embedding_model", settings.ai_embedding_model
    )
    restart_fields = []
    if configured_embedding_provider != settings.ai_embedding_provider:
        restart_fields.append("embedding_provider")
    if configured_embedding_model != settings.ai_embedding_model:
        restart_fields.append("embedding_model")
    return {
        "theme": ui.get("theme", "system"),
        "today_include_muted": ui.get("today_include_muted", False),
        "today_include_archived": ui.get("today_include_archived", False),
        "remote_search_limit": ui.get("remote_search_limit", settings.remote_search_limit),
        "max_scan_messages": ui.get("max_scan_messages", settings.max_scan_messages),
        "llm_batch_messages": ui.get("llm_batch_messages", settings.llm_batch_messages),
        "llm_batch_tokens": min(8192, int(settings.llm_context_tokens * 0.6)),
        "attachment_cache_bytes": ui.get("cache_limit_bytes", settings.attachment_cache_bytes),
        "cache_limit_bytes": ui.get("cache_limit_bytes", settings.attachment_cache_bytes),
        "ai_enabled": effective_ai_enabled,
        "ai_configured": runtime_configured,
        "ai_api_key_configured": deepseek_key_configured,
        "ai_provider": runtime_provider,
        "ai_model": runtime_model,
        "embedding_provider": configured_embedding_provider,
        "embedding_model": configured_embedding_model,
        "today_sources": ui.get("today_sources", []),
        "ai": {
            "provider": runtime_provider,
            "configured": runtime_configured,
            "enabled": effective_ai_enabled,
            "base_url": (
                DeepSeekChatModel.BASE_URL
                if runtime_provider == "deepseek"
                else settings.ai_base_url
            ),
            "chat_model": runtime_model,
            "embedding_model": settings.ai_embedding_model,
            "api_key_configured": runtime_api_key_configured,
        },
        "telegram_api_configured": bool(
            settings.telegram_api_id and settings.telegram_api_hash
        ),
        "semantic_enabled": request.app.state.semantic.enabled,
        "semantic_configured": request.app.state.semantic.configured,
        "semantic_available": request.app.state.semantic.available,
        "embedding_runtime_model": request.app.state.semantic.model_name,
        "restart_required": bool(restart_fields),
        "restart_required_fields": restart_fields,
        "settings_note": (
            "Embedding provider/model changes take effect after restarting Relora. AI is off until explicitly enabled. Cloud chat receives only Agent-selected context; remote embeddings receive verified semantic chunks and query text. API keys remain local and are never returned by the API"
            if restart_fields
            else "AI is off until explicitly enabled. Cloud chat receives only Agent-selected context; remote embeddings receive verified semantic chunks and query text. API keys remain local and are never returned by the API"
        ),
    }


@router.patch("/settings")
async def update_settings(
    payload: UiSettingsPatch, request: Request, session: Db, _admin=Depends(csrf_admin)
) -> dict[str, Any]:
    async with request.app.state.settings_update_lock:
        # Authentication uses this session before the endpoint acquires the lock.
        # End that read transaction so every serialized writer builds its candidate
        # from the settings committed by the preceding writer.
        try:
            await session.rollback()
        except SQLAlchemyError:
            raise HTTPException(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Failed to save settings",
            ) from None
        return await _update_settings_locked(payload, request, session, _admin)


async def _update_settings_locked(
    payload: UiSettingsPatch, request: Request, session: AsyncSession, _admin: Any
) -> dict[str, Any]:
    manager = request.app.state.chat_models
    row = await session.get(AppSetting, "ui")
    current_ui = dict(row.value or {}) if row else {}
    secret_row = await session.get(AppSetting, DEEPSEEK_SETTING_KEY)
    stored_deepseek_key = (
        str((secret_row.value or {}).get("api_key") or "") if secret_row else ""
    )

    supplied_key = (
        payload.ai_api_key.get_secret_value() if payload.ai_api_key is not None else None
    )
    if supplied_key is not None:
        supplied_key = supplied_key.strip() or None
    if payload.clear_ai_api_key and supplied_key:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Cannot replace and clear the DeepSeek API key in the same request",
        )

    runtime = manager.snapshot()
    current_provider = str(current_ui.get("ai_provider", runtime.provider))
    provider_explicit = "ai_provider" in payload.model_fields_set
    candidate_provider = payload.ai_provider or current_provider
    if supplied_key:
        if provider_explicit and candidate_provider != "deepseek":
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "A DeepSeek API key can only be used with the DeepSeek provider",
            )
        candidate_provider = "deepseek"
    if payload.clear_ai_api_key:
        candidate_provider = "disabled"

    model_explicit = "ai_model" in payload.model_fields_set
    candidate_model = (
        payload.ai_model
        if model_explicit and payload.ai_model is not None
        else (
            current_ui.get("ai_model", runtime.model_name)
            if candidate_provider == current_provider
            else None
        )
    )
    candidate_model = str(candidate_model).strip() if candidate_model else None
    if candidate_provider == "deepseek":
        candidate_model = candidate_model or DeepSeekChatModel.DEFAULT_MODEL
        if candidate_model not in DEEPSEEK_MODELS:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "Unsupported DeepSeek model",
            )

    candidate_deepseek_key = (
        None
        if payload.clear_ai_api_key
        else supplied_key or stored_deepseek_key or (
            request.app.state.settings.ai_api_key
            if candidate_provider == "deepseek"
            and request.app.state.settings.ai_provider == "deepseek"
            else None
        )
    )
    candidate_ai_enabled = (
        bool(payload.ai_enabled)
        if payload.ai_enabled is not None
        else bool(current_ui.get("ai_enabled", False) and runtime.configured)
    )
    deepseek_model_changed = (
        candidate_provider == "deepseek"
        and runtime.provider == "deepseek"
        and runtime.model_name != candidate_model
    )
    entering_deepseek = (
        candidate_provider == "deepseek" and runtime.provider != "deepseek"
    )
    deepseek_reconsent_required = bool(
        supplied_key or entering_deepseek or deepseek_model_changed
    )
    if deepseek_reconsent_required and payload.ai_enabled is not True:
        candidate_ai_enabled = False
    if payload.clear_ai_api_key:
        candidate_ai_enabled = False
    elif candidate_provider == "disabled" and payload.ai_enabled is not True:
        candidate_ai_enabled = False

    first_deepseek_configuration = (
        candidate_provider == "deepseek" and not runtime.configured
    )
    if payload.ai_enabled is True and (
        deepseek_reconsent_required or first_deepseek_configuration
    ):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Save and verify the DeepSeek configuration before enabling AI",
        )

    candidate_configured = _chat_settings_configured(
        request,
        candidate_provider,
        candidate_model,
        candidate_deepseek_key,
        runtime_provider=runtime.provider,
        runtime_model=runtime.model_name,
        runtime_configured=runtime.configured,
    )
    if candidate_ai_enabled and not candidate_configured:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Configure a chat model before enabling AI",
        )

    deepseek_changed = candidate_provider == "deepseek" and (
        supplied_key is not None
        or runtime.provider != "deepseek"
        or runtime.model_name != candidate_model
    )
    if deepseek_changed:
        if not candidate_deepseek_key:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "A DeepSeek API key is required",
            )
        try:
            await manager.validate_deepseek(candidate_deepseek_key, candidate_model)
        except AiProviderError as exc:
            raise _ai_provider_http_error(exc) from exc

    updates = payload.model_dump(
        exclude_none=True,
        exclude={"ai_api_key", "clear_ai_api_key"},
    )
    updates.update(
        {
            "ai_provider": candidate_provider,
            "ai_model": candidate_model,
            "ai_enabled": candidate_ai_enabled,
        }
    )
    if row is None:
        row = AppSetting(key="ui", value={})
        session.add(row)
    row.value = {**current_ui, **updates}
    if payload.clear_ai_api_key and secret_row is not None:
        await session.delete(secret_row)
    elif supplied_key:
        if secret_row is None:
            secret_row = AppSetting(key=DEEPSEEK_SETTING_KEY, value={}, secret=True)
            session.add(secret_row)
        secret_row.value = {"api_key": supplied_key}
        secret_row.secret = True
    try:
        await session.commit()
    except SQLAlchemyError:
        try:
            await session.rollback()
        except SQLAlchemyError:
            pass
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "Failed to save settings",
        ) from None

    if candidate_provider == "deepseek":
        runtime_key = candidate_deepseek_key
    elif (
        candidate_provider == "openai-compatible"
        and request.app.state.settings.ai_provider == "openai-compatible"
    ):
        runtime_key = request.app.state.settings.ai_api_key
    else:
        runtime_key = None
    runtime_changed = (
        supplied_key is not None
        or bool(payload.clear_ai_api_key)
        or runtime.provider != candidate_provider
        or runtime.model_name != candidate_model
    )
    if runtime_changed:
        manager.configure(candidate_provider, candidate_model, runtime_key)
    effective_ai_enabled = candidate_ai_enabled and manager.configured
    request.app.state.semantic.set_enabled(candidate_ai_enabled)
    request.app.state.agent.set_ai_enabled(effective_ai_enabled)
    request.app.state.today.set_ai_enabled(effective_ai_enabled)
    if payload.ai_enabled is not None or runtime_changed:
        if candidate_ai_enabled:
            try:
                await request.app.state.jobs.enqueue(
                    "semantic_rebuild_all",
                    {},
                    job_id=f"semantic-rebuild:{request.app.state.semantic.model_name or 'disabled'}",
                    rerun_complete=True,
                )
            except Exception:
                # Settings and the live chat runtime have already been updated.
                # Rebuilding the local semantic index is best-effort and must not
                # turn a successfully committed settings change into a false 500.
                pass
    return await public_settings(request, _admin)


def _chat_settings_configured(
    request: Request,
    provider: str,
    model: str | None,
    api_key: str | None,
    *,
    runtime_provider: str,
    runtime_model: str | None,
    runtime_configured: bool,
) -> bool:
    if provider == "deepseek":
        return bool(api_key and model in DEEPSEEK_MODELS)
    if provider == "ollama":
        return bool(request.app.state.settings.ai_base_url and model)
    if provider == "openai-compatible":
        return bool(request.app.state.settings.ai_base_url and model)
    return bool(
        provider == runtime_provider
        and model == runtime_model
        and runtime_configured
    )


def _ai_provider_http_error(exc: AiProviderError) -> HTTPException:
    response_status = {
        "authentication_failed": status.HTTP_401_UNAUTHORIZED,
        "insufficient_balance": status.HTTP_402_PAYMENT_REQUIRED,
        "rate_limited": status.HTTP_429_TOO_MANY_REQUESTS,
        "unavailable": status.HTTP_503_SERVICE_UNAVAILABLE,
    }.get(exc.code, status.HTTP_422_UNPROCESSABLE_CONTENT)
    return HTTPException(response_status, str(exc))


@router.get("/sync/status")
async def sync_status(request: Request, session: Db, _admin=Depends(current_admin)) -> dict[str, Any]:
    telegram = await request.app.state.gateway.status()
    chat_count = await session.scalar(select(func.count(Chat.id))) or 0
    message_count = await session.scalar(select(func.count(Message.id))) or 0
    queued = await session.scalar(
        select(func.count(Job.id)).where(Job.status.in_(["queued", "running"]))
    ) or 0
    from .models import MessageSource

    last_message_sync = await session.scalar(select(func.max(MessageSource.discovered_at)))
    last_state_sync = await session.scalar(select(func.max(TelegramState.last_catch_up_at)))
    last_synced_at = max(
        (
            value if value.tzinfo else value.replace(tzinfo=timezone.utc)
            for value in (last_message_sync, last_state_sync)
            if value is not None
        ),
        default=None,
    )
    attachment_bytes = await session.scalar(
        select(func.coalesce(func.sum(Attachment.size_bytes), 0)).where(
            Attachment.cached.is_(True)
        )
    ) or 0
    database_bytes = _database_size(request.app.state.settings.resolved_database_url)
    return {
        "telegram": asdict(telegram),
        "chat_count": chat_count,
        "cached_message_count": message_count,
        "pending_jobs": queued,
        "last_synced_at": last_synced_at,
        "cache_size_bytes": int(database_bytes + attachment_bytes),
        "history_backfill": False,
    }


@router.post("/sync/retry")
async def sync_retry(request: Request, _admin=Depends(csrf_admin)) -> dict[str, Any]:
    try:
        gateway_status = await request.app.state.gateway.status()
        if not gateway_status.connected or not gateway_status.authorized:
            raise ConnectionError("Telegram is offline or not authorized")
        await request.app.state.gateway.catch_up()
        count = await request.app.state.sync.refresh_dialogs()
        await request.app.state.jobs.enqueue(
            "dialog_catalog_refresh",
            {"limit": 5000},
            job_id="dialog-catalog:default",
            rerun_complete=True,
        )
        return {"status": "complete", "dialogs": count}
    except Exception as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Telegram synchronization unavailable"
        ) from exc


@router.post("/cache/clear")
async def clear_local_cache(
    payload: CacheClearRequest, request: Request, session: Db, _admin=Depends(csrf_admin)
) -> dict[str, Any]:
    reclaimed_bytes = 0
    if payload.attachments_only:
        conditions = [Attachment.cached.is_(True)]
        if payload.chat_id is not None or payload.start is not None or payload.end is not None:
            conditions.append(Attachment.message_id == Message.id)
            if payload.chat_id is not None:
                conditions.append(Message.chat_id == payload.chat_id)
            if payload.start is not None:
                conditions.append(Message.sent_at >= payload.start)
            if payload.end is not None:
                conditions.append(Message.sent_at <= payload.end)
        attachments = list((await session.scalars(select(Attachment).where(*conditions))).all())
        paths = [item.local_path for item in attachments if item.local_path]
        reclaimed_bytes = sum(item.size_bytes or 0 for item in attachments)
        for item in attachments:
            item.cached = False
            item.local_path = None
            message = await session.get(Message, item.message_id)
            if message:
                message.media = {**(message.media or {}), "cached": False}
        removed = 0
    else:
        removed, paths, affected_chat_ids = await clear_cache(
            session, chat_id=payload.chat_id, start=payload.start, end=payload.end
        )
    await session.commit()
    for path in paths:
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            pass
    if not payload.attachments_only:
        for affected_chat_id in affected_chat_ids:
            await request.app.state.semantic.rebuild_chat(affected_chat_id)
    return {
        "removed_messages": removed,
        "deleted_messages": removed,
        "reclaimed_bytes": reclaimed_bytes,
        "coverage_invalidated": True,
        "note": "Affected history coverage was cleared and will be rebuilt on demand",
    }


@router.post("/attachments/{attachment_id}/cache")
async def cache_attachment(
    attachment_id: int, request: Request, session: Db, _admin=Depends(csrf_admin)
) -> dict[str, Any]:
    attachment = await session.get(Attachment, attachment_id)
    if not attachment:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Attachment not found")
    if attachment.cached and attachment.local_path and Path(attachment.local_path).exists():
        attachment.last_accessed_at = __import__("datetime").datetime.now(
            __import__("datetime").timezone.utc
        )
        await session.commit()
        return {
            "id": attachment.id,
            "cached": True,
            "content_url": f"/api/v1/attachments/{attachment.id}/content",
        }
    message = await session.get(Message, attachment.message_id)
    if not message or message.deleted_at is not None:
        raise HTTPException(status.HTTP_410_GONE, "Source message was deleted")
    suffix = Path(attachment.file_name or "").suffix[:16]
    destination = request.app.state.settings.attachment_dir / f"{uuid.uuid4().hex}{suffix}"
    try:
        downloaded = await request.app.state.gateway.download_attachment(
            message.peer_id, message.telegram_message_id, destination
        )
    except FileNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Telegram attachment not found") from exc
    except Exception as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Telegram attachment download unavailable"
        ) from exc
    resolved_root = request.app.state.settings.attachment_dir.resolve()
    resolved = Path(downloaded).resolve()
    if resolved_root not in resolved.parents:
        resolved.unlink(missing_ok=True)
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Unsafe attachment path")
    attachment.local_path = str(resolved)
    attachment.cached = True
    attachment.size_bytes = resolved.stat().st_size
    attachment.last_accessed_at = __import__("datetime").datetime.now(
        __import__("datetime").timezone.utc
    )
    message.media = {
        **(message.media or {}),
        "id": attachment.id,
        "local_attachment_id": attachment.id,
        "cached": True,
    }
    await session.commit()
    ui_row = await session.get(AppSetting, "ui")
    cache_limit = int(
        (ui_row.value or {}).get(
            "cache_limit_bytes", request.app.state.settings.attachment_cache_bytes
        )
        if ui_row
        else request.app.state.settings.attachment_cache_bytes
    )
    await _evict_attachment_cache(
        session,
        cache_limit,
        preserve_id=attachment.id,
    )
    return {
        "id": attachment.id,
        "cached": True,
        "content_url": f"/api/v1/attachments/{attachment.id}/content",
    }


@router.get("/attachments/{attachment_id}/content")
async def attachment_content(
    attachment_id: int, session: Db, _admin=Depends(current_admin)
) -> FileResponse:
    attachment = await session.get(Attachment, attachment_id)
    if not attachment:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Attachment not found")
    if not attachment.cached or not attachment.local_path:
        raise HTTPException(status.HTTP_409_CONFLICT, "Attachment is not cached")
    path = Path(attachment.local_path)
    if not path.is_file():
        attachment.cached = False
        attachment.local_path = None
        await session.commit()
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Cached attachment file is missing")
    attachment.last_accessed_at = __import__("datetime").datetime.now(
        __import__("datetime").timezone.utc
    )
    await session.commit()
    safe_name = Path(attachment.file_name or path.name).name.replace("\r", "").replace("\n", "")
    return FileResponse(
        path,
        media_type=attachment.mime_type or "application/octet-stream",
        filename=safe_name,
        content_disposition_type="attachment",
    )


@router.get("/events")
async def global_events(request: Request, _admin=Depends(current_admin)):
    return StreamingResponse(
        request.app.state.events.subscribe("*"), media_type="text/event-stream"
    )


def _chat_view(chat: Chat) -> dict[str, Any]:
    return {
        "id": chat.id,
        "peer_id": chat.peer_id,
        "kind": chat.kind,
        "title": chat.title,
        "username": chat.username,
        "pinned": chat.pinned,
        "muted": chat.muted,
        "archived": chat.archived,
        "bot": chat.bot,
        "unread_count": chat.unread_count,
        "top_message_id": chat.top_message_id,
        "last_message_at": chat.last_message_at,
        "today_enabled": chat.today_enabled,
    }


async def _evict_attachment_cache(
    session: AsyncSession, limit: int, *, preserve_id: int
) -> None:
    cached = list(
        (
            await session.scalars(
                select(Attachment)
                .where(Attachment.cached.is_(True))
                .order_by(Attachment.last_accessed_at.asc().nullsfirst())
            )
        ).all()
    )
    total = sum(item.size_bytes or 0 for item in cached)
    for item in cached:
        if total <= limit:
            break
        if item.id == preserve_id and len(cached) > 1:
            continue
        if item.local_path:
            try:
                Path(item.local_path).unlink(missing_ok=True)
            except OSError:
                continue
        total -= item.size_bytes or 0
        item.cached = False
        item.local_path = None
        message = await session.get(Message, item.message_id)
        if message:
            message.media = {**(message.media or {}), "cached": False}
    await session.commit()


def _encode_chat_cursor(chat: Chat) -> str:
    timestamp = (
        chat.last_message_at.isoformat()
        if chat.last_message_at
        else datetime(1970, 1, 1, tzinfo=timezone.utc).isoformat()
    )
    raw = json.dumps([int(chat.pinned), timestamp, chat.id], separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_chat_cursor(value: str) -> tuple[int, datetime, int]:
    padding = "=" * (-len(value) % 4)
    raw = base64.urlsafe_b64decode(value + padding).decode()
    pinned, timestamp, chat_id = json.loads(raw)
    parsed = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(pinned), parsed, int(chat_id)


def _database_size(url: str) -> int:
    if not url.startswith("sqlite") or ":memory:" in url or "///" not in url:
        return 0
    base = Path(url.split("///", 1)[1])
    total = 0
    for candidate in (base, Path(str(base) + "-wal"), Path(str(base) + "-shm")):
        try:
            total += candidate.stat().st_size
        except OSError:
            pass
    return total


def _telegram_http_error(exc: Exception, fallback: str) -> HTTPException:
    name = type(exc).__name__.casefold()
    if "floodwait" in name or "ratelimit" in name:
        return HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Telegram rate limit; retry later")
    if isinstance(exc, (ValueError, PermissionError)) or any(
        value in name
        for value in (
            "phonecodeinvalid",
            "phonecodeexpired",
            "passwordhashinvalid",
            "phoneinvalid",
        )
    ):
        return HTTPException(status.HTTP_400_BAD_REQUEST, fallback)
    return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Telegram unavailable")
