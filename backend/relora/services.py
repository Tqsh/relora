from __future__ import annotations

import asyncio
import contextlib
import json
import re
import uuid
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.orm import selectinload

from .ai import AiMessage, ChatModel, DeterministicChatModel
from .config import Settings
from .database import Database
from .events import EventBroker
from .models import (
    AskBatch,
    AskRun,
    Attachment,
    AppSetting,
    Chat,
    Contact,
    Evidence,
    HistorySegment,
    Message,
    SearchResult,
    SearchRun,
    TelegramState,
    TodayItem,
)
from .repositories import (
    ACCOUNT_ID,
    _message_view,
    add_history_segment,
    local_search,
    mark_deleted,
    persist_search_results,
    upsert_chat,
    upsert_message,
)
from .schemas import (
    AskRequest,
    AskRunView,
    Coverage,
    EvidenceView,
    SearchFilters,
    SearchRequest,
    SearchRunView,
    TimeRange,
)
from .semantic import SemanticIndexService
from .telegram import DeletedMessage, TelegramGateway, TelegramMessage


async def _runtime_ui(database: Database) -> dict[str, Any]:
    async with database.sessions() as session:
        row = await session.get(AppSetting, "ui")
        return dict(row.value or {}) if row else {}


class TelegramSyncService:
    def __init__(
        self,
        database: Database,
        gateway: TelegramGateway,
        events: EventBroker,
        semantic: SemanticIndexService,
    ) -> None:
        self.database = database
        self.gateway = gateway
        self.events = events
        self.semantic = semantic

    async def start(self) -> None:
        await self.gateway.start(self.on_message, self.on_delete)
        status = await self.gateway.status()
        if status.authorized:
            # Catch-up is an update replay only; this intentionally does not hydrate history.
            await self.gateway.catch_up()
            await self.refresh_dialogs()
            await self.refresh_contacts()

    async def stop(self) -> None:
        await self.gateway.stop()

    async def refresh_dialogs(self, limit: int = 200) -> int:
        dialogs = await self.gateway.list_dialogs(limit)
        async with self.database.sessions() as session:
            for dialog in dialogs:
                await upsert_chat(session, dialog)
            state = await session.scalar(
                select(TelegramState).where(TelegramState.account_id == ACCOUNT_ID)
            )
            now = datetime.now(timezone.utc)
            if state is None:
                state = TelegramState(account_id=ACCOUNT_ID)
                session.add(state)
            state.status = "connected"
            state.last_connected_at = now
            state.last_catch_up_at = now
            await session.commit()
        await self.events.publish("*", "dialogs.updated", {"count": len(dialogs)})
        return len(dialogs)

    async def refresh_contacts(self) -> int:
        contacts = await self.gateway.list_contacts()
        async with self.database.sessions() as session:
            for value in contacts:
                item = await session.scalar(
                    select(Contact).where(
                        Contact.account_id == ACCOUNT_ID,
                        Contact.telegram_user_id == int(value["id"]),
                    )
                )
                if item is None:
                    item = Contact(
                        account_id=ACCOUNT_ID,
                        telegram_user_id=int(value["id"]),
                    )
                    session.add(item)
                item.name = str(value.get("name") or "")
                item.username = value.get("username")
                item.phone = value.get("phone")
                item.bot = bool(value.get("bot", False))
            await session.commit()
        return len(contacts)

    async def on_message(self, item: TelegramMessage, source: str) -> None:
        async with self.database.sessions() as session:
            message = await upsert_message(session, item, source)
            await session.commit()
            identifier = message.id
            chat_id = message.chat_id
            telegram_message_id = message.telegram_message_id
        await self.semantic.rebuild_containing_message(chat_id, telegram_message_id)
        await self.events.publish("*", "message.updated", {"message_id": identifier})

    async def on_delete(self, items: list[DeletedMessage]) -> None:
        paths: list[str] = []
        affected: set[tuple[int, int]] = set()
        async with self.database.sessions() as session:
            for item in items:
                conditions = [Message.telegram_message_id == item.message_id]
                if item.peer_id is not None:
                    conditions.append(Message.peer_id == item.peer_id)
                matches = list((await session.scalars(select(Message).where(*conditions))).all())
                affected.update(
                    (message.chat_id, message.telegram_message_id) for message in matches
                )
                paths.extend(await mark_deleted(session, item.message_id, item.peer_id))
            await session.commit()
        for chat_id, telegram_message_id in affected:
            await self.semantic.rebuild_containing_message(chat_id, telegram_message_id)
        for path in paths:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass
        await self.events.publish("*", "message.deleted", {"count": len(items)})

    async def hydrate(
        self,
        chat_id: int,
        *,
        limit: int,
        before_message_id: int | None,
        around_message_id: int | None,
        source: str = "history_page",
    ) -> Coverage:
        async with self.database.sessions() as session:
            chat = await session.get(Chat, chat_id)
            if not chat:
                raise LookupError("chat not found")
            peer_id = chat.peer_id
        page = await self.gateway.hydrate(
            peer_id,
            limit=limit,
            before_message_id=before_message_id,
            around_message_id=around_message_id,
        )
        async with self.database.sessions() as session:
            saved: list[Message] = []
            segment_id: int | None = None
            segment: HistorySegment | None = None
            for item in page.messages:
                saved.append(await upsert_message(session, item, source))
            if around_message_id is None:
                segment = await add_history_segment(
                    session,
                    chat_id,
                    saved,
                    source=source,
                    reaches_latest=page.reaches_latest,
                    reaches_oldest=page.reaches_oldest,
                    bridge_message_id=before_message_id,
                )
                segment_id = segment.id if segment else None
            await session.commit()
        if segment_id is not None:
            await self.semantic.rebuild_segment_by_id(segment_id)
        merged_complete = bool(
            segment and segment.reaches_latest and segment.reaches_oldest
        )
        merged_range = (
            TimeRange(start=_as_utc(segment.oldest_at), end=_as_utc(segment.newest_at))
            if segment
            else _range_for_telegram(page.messages)
        )
        coverage = Coverage(
            mode="telegram_history",
            complete=merged_complete if around_message_id is None else False,
            scanned_messages=len(page.messages),
            cached_messages=0,
            remote_messages=len(page.messages),
            actual_time_range=merged_range,
            remaining_cursor=(
                None
                if merged_complete
                else str(page.next_cursor) if page.has_more and page.next_cursor else None
            ),
            limitations=(
                []
                if merged_complete
                else [
                    "Fetched context is best-effort and does not extend continuous coverage"
                    if around_message_id is not None
                    else "The requested history range is not fully cached"
                ]
            ),
        )
        await self.events.publish(
            "*", "cache.hydrated", {"chat_id": chat_id, "coverage": coverage.model_dump(mode="json")}
        )
        return coverage


class FederatedSearchService:
    def __init__(
        self,
        database: Database,
        gateway: TelegramGateway,
        events: EventBroker,
        settings: Settings,
    ) -> None:
        self.database = database
        self.gateway = gateway
        self.events = events
        self.settings = settings
        self._tasks: set[asyncio.Task[None]] = set()

    async def create(self, request: SearchRequest) -> SearchRunView:
        run_id = uuid.uuid4().hex
        ui = await _runtime_ui(self.database)
        limit = min(
            1000,
            request.remote_limit
            or int(ui.get("remote_search_limit", self.settings.remote_search_limit)),
        )
        async with self.database.sessions() as session:
            local = await local_search(session, request.query, request.filters, limit=limit)
            run = SearchRun(
                id=run_id,
                query=request.query,
                chat_id=request.filters.chat_id,
                filters=request.filters.model_dump(mode="json"),
                status="searching_remote",
                coverage=Coverage(
                    mode="federated",
                    complete=False,
                    cached_messages=len(local),
                    limitations=["Telegram search is still running"],
                ).model_dump(mode="json"),
            )
            session.add(run)
            await session.flush()
            await persist_search_results(session, run_id, [row[0] for row in local], [])
            await session.commit()
        task = asyncio.create_task(
            self._remote(run_id, request, limit), name=f"search-{run_id}"
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return await self.get(run_id)

    async def stop(self) -> None:
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks.clear()

    async def recover(self) -> None:
        async with self.database.sessions() as session:
            runs = list(
                (
                    await session.scalars(
                        select(SearchRun).where(SearchRun.status == "searching_remote")
                    )
                ).all()
            )
        for run in runs:
            filters = SearchFilters.model_validate(run.filters or {})
            request = SearchRequest(query=run.query, filters=filters)
            ui = await _runtime_ui(self.database)
            task = asyncio.create_task(
                self._remote(
                    run.id,
                    request,
                    min(1000, int(ui.get("remote_search_limit", self.settings.remote_search_limit))),
                ),
                name=f"search-recover-{run.id}",
            )
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _remote(self, run_id: str, request: SearchRequest, limit: int) -> None:
        try:
            peer_id = None
            if request.filters.chat_id is not None:
                async with self.database.sessions() as session:
                    chat = await session.get(Chat, request.filters.chat_id)
                    peer_id = chat.peer_id if chat else None
            remote = await self.gateway.remote_search(
                request.query,
                peer_id=peer_id,
                limit=limit,
                start=request.filters.start,
                end=request.filters.end,
                sender_id=request.filters.sender_id,
                attachment_type=request.filters.attachment_type,
            )
            async with self.database.sessions() as session:
                local_rows = await local_search(session, request.query, request.filters, limit=limit)
                saved: list[Message] = []
                for item in remote:
                    saved_message = await upsert_message(session, item, "server_search")
                    if _message_matches(saved_message, request.filters):
                        saved.append(saved_message)
                # Deliberately no history-segment update: server search results are isolated hits.
                await persist_search_results(
                    session, run_id, [row[0] for row in local_rows], saved
                )
                run = await session.get(SearchRun, run_id)
                if run:
                    run.status = "complete"
                    run.coverage = Coverage(
                        mode="federated",
                        # Telegram search is relevance-ranked and capped, never a proof of
                        # exhaustive history coverage.
                        complete=False,
                        cached_messages=len(local_rows),
                        remote_messages=len(saved),
                        limitations=[
                            "Telegram keyword search is capped and may not find uncached semantic matches",
                            "Telegram sender/date/media filtering is best-effort within a bounded remote scan",
                        ],
                    ).model_dump(mode="json")
                await session.commit()
            await self.events.publish(run_id, "search.complete", {"run_id": run_id})
        except Exception as exc:
            async with self.database.sessions() as session:
                run = await session.get(SearchRun, run_id)
                if run:
                    run.status = "offline"
                    run.error = _safe_error(exc)
                    run.coverage = Coverage(
                        mode="cache_only",
                        complete=False,
                        limitations=["Telegram is unavailable; results are local cache only"],
                    ).model_dump(mode="json")
                    await session.commit()
            await self.events.publish(run_id, "search.offline", {"run_id": run_id})

    async def get(self, run_id: str) -> SearchRunView:
        async with self.database.sessions() as session:
            run = await session.get(SearchRun, run_id)
            if not run:
                raise LookupError("search run not found")
            rows = list(
                (
                    await session.execute(
                        select(SearchResult, Message, Chat.title)
                        .join(Message, Message.id == SearchResult.message_id)
                        .join(Chat, Chat.id == Message.chat_id)
                        .where(SearchResult.run_id == run_id)
                        .order_by(SearchResult.rrf_score.desc(), Message.sent_at.desc())
                    )
                ).all()
            )
            return SearchRunView(
                id=run.id,
                query=run.query,
                status=run.status,
                results=[
                    _message_view(message, title, origin=result.origin, score=result.rrf_score)
                    for result, message, title in rows
                ],
                coverage=Coverage.model_validate(run.coverage),
                error=run.error,
            )


class AskOrchestrator:
    def __init__(
        self,
        database: Database,
        gateway: TelegramGateway,
        events: EventBroker,
        settings: Settings,
        model: ChatModel | None = None,
        semantic: SemanticIndexService | None = None,
    ) -> None:
        self.database = database
        self.gateway = gateway
        self.events = events
        self.settings = settings
        self.model = model or DeterministicChatModel()
        self.fallback_model = DeterministicChatModel()
        self.ai_enabled = False
        self.semantic = semantic or SemanticIndexService(database)
        self._tasks: set[asyncio.Task[None]] = set()
        self._run_locks: dict[str, asyncio.Lock] = {}

    def set_ai_enabled(self, enabled: bool) -> None:
        self.ai_enabled = bool(enabled)

    @property
    def active_model(self) -> ChatModel:
        return self.model if self.ai_enabled else self.fallback_model

    async def create(self, request: AskRequest) -> AskRunView:
        run_id = uuid.uuid4().hex
        ui = await _runtime_ui(self.database)
        async with self.database.sessions() as session:
            session.add(
                AskRun(
                    id=run_id,
                    question=request.question,
                    chat_id=request.chat_id,
                    requested_start=request.start,
                    requested_end=request.end,
                    max_scan_messages=request.max_scan_messages
                    or min(
                        50000,
                        int(ui.get("max_scan_messages", self.settings.max_scan_messages)),
                    ),
                    llm_batch_messages=request.llm_batch_messages
                    or min(
                        int(ui.get("llm_batch_messages", self.settings.llm_batch_messages)),
                        100,
                    ),
                    status="queued",
                    coverage=Coverage(mode="ask", complete=False).model_dump(mode="json"),
                )
            )
            await session.commit()
        self._schedule(run_id, continuation=False)
        return await self.get(run_id)

    async def stop(self) -> None:
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks.clear()

    async def recover(self) -> None:
        async with self.database.sessions() as session:
            runs = list(
                (
                    await session.scalars(
                        select(AskRun).where(
                            AskRun.status.in_(["queued", "scanning", "answering"])
                        )
                    )
                ).all()
            )
            for run in runs:
                run.status = "queued"
            await session.commit()
        for run in runs:
            # Existing batches make recovery equivalent to a cursor continuation.
            self._schedule(run.id, continuation=bool(run.remaining_cursor or run.scanned_messages))

    async def continue_run(self, run_id: str) -> AskRunView:
        lock = self._run_locks.setdefault(run_id, asyncio.Lock())
        async with lock:
            async with self.database.sessions() as session:
                run = await session.get(AskRun, run_id)
                if not run:
                    raise LookupError("ask run not found")
                if run.status in {"queued", "scanning", "answering"}:
                    return await self.get(run_id)
                if not run.remaining_cursor:
                    return await self.get(run_id)
                run.status = "queued"
                await session.commit()
            self._schedule(run_id, continuation=True)
        return await self.get(run_id)

    def _schedule(self, run_id: str, *, continuation: bool) -> None:
        task = asyncio.create_task(
            self._execute(run_id, continuation=continuation), name=f"ask-{run_id}"
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _execute(self, run_id: str, *, continuation: bool) -> None:
        lock = self._run_locks.setdefault(run_id, asyncio.Lock())
        async with lock:
            try:
                async with self.database.sessions() as session:
                    run = await session.get(AskRun, run_id)
                    if not run:
                        return
                    run.status = "scanning"
                    chat_id = run.chat_id
                    max_scan = max(1, run.max_scan_messages)
                    requested_start = _as_utc(run.requested_start)
                    requested_end = _as_utc(run.requested_end)
                    question = run.question
                    existing_batches = list(
                        (
                            await session.scalars(
                                select(AskBatch)
                                .where(AskBatch.run_id == run_id)
                                .order_by(AskBatch.batch_index)
                            )
                        ).all()
                    )
                    # A crash between the provider call and batch commit may leave a
                    # running row. Reuse its index by removing only incomplete state;
                    # completed batches are immutable and form the durable cursor.
                    incomplete_batches = [
                        batch for batch in existing_batches if batch.status != "complete"
                    ]
                    for batch in incomplete_batches:
                        await session.delete(batch)
                    completed_batches = [
                        batch for batch in existing_batches if batch.status == "complete"
                    ]
                    processed_ids = {
                        int(message_id)
                        for batch in completed_batches
                        for message_id in (batch.message_ids or [])
                    }
                    prior_findings = [
                        finding
                        for batch in completed_batches
                        for finding in (batch.findings or [])
                    ]
                    expected_revisions: dict[int, int] = {
                        int(message_id): int(revision)
                        for batch in completed_batches
                        for message_id, revision in (batch.message_revisions or {}).items()
                    }
                    prior_remote_ids = {
                        int(message_id)
                        for batch in completed_batches
                        for message_id in (batch.remote_message_ids or [])
                    }
                    next_batch_index = (
                        max((batch.batch_index for batch in completed_batches), default=-1) + 1
                    )
                    previous_coverage = Coverage.model_validate(run.coverage or {"mode": "ask"})
                    stored_cursor = run.remaining_cursor if continuation else None
                    await session.commit()

                remote_ids_this_step: set[int] = set()
                remote_complete = False
                telegram_cursor: int | None = None
                remaining_cursor: str | None = (
                    None
                    if stored_cursor and stored_cursor.startswith("local:")
                    else stored_cursor
                )
                newly_available_ids: set[int] = set()
                cache_range_covered = False
                run_limitations: list[str] = []
                remote_unavailable = False
                if chat_id is not None:
                    async with self.database.sessions() as session:
                        chat = await session.get(Chat, chat_id)
                        if not chat:
                            raise LookupError("chat not found")
                        peer_id = chat.peer_id
                        cache_range_covered = await _range_covered(
                            session, chat_id, requested_start, requested_end
                        )
                        if stored_cursor and not stored_cursor.startswith("local:"):
                            try:
                                telegram_cursor = int(stored_cursor)
                            except ValueError:
                                telegram_cursor = await _initial_history_cursor(
                                    session, chat_id, requested_start, requested_end
                                )
                        elif not cache_range_covered:
                            telegram_cursor = await _initial_history_cursor(
                                session, chat_id, requested_start, requested_end
                            )
                    remote_complete = cache_range_covered
                    checked_this_step: set[int] = set()
                    # A verified cached range never triggers an RPC. Otherwise begin at
                    # the nearest known continuous boundary so a cached head segment is
                    # not fetched again merely to reach a middle gap.
                    while not cache_range_covered and len(checked_this_step) < max_scan:
                        page_limit = min(200, max_scan - len(checked_this_step))
                        try:
                            page = await self.gateway.hydrate(
                                peer_id,
                                limit=page_limit,
                                before_message_id=telegram_cursor,
                            )
                        except Exception:
                            remote_unavailable = True
                            remaining_cursor = str(
                                telegram_cursor if telegram_cursor is not None else 0
                            )
                            run_limitations.append(
                                "Telegram is unavailable; Ask used the local cache only"
                            )
                            break
                        async with self.database.sessions() as session:
                            saved = [
                                await upsert_message(session, item, "ask_scan")
                                for item in page.messages
                            ]
                            for item in saved:
                                if item.id not in processed_ids and item.id not in checked_this_step:
                                    checked_this_step.add(item.id)
                                    newly_available_ids.add(item.id)
                                    remote_ids_this_step.add(item.id)
                            segment = await add_history_segment(
                                session,
                                chat_id,
                                saved,
                                source="ask_scan",
                                reaches_latest=telegram_cursor is None,
                                reaches_oldest=page.reaches_oldest,
                                bridge_message_id=telegram_cursor,
                            )
                            segment_id = segment.id if segment else None
                            if segment is not None and page.next_cursor is not None:
                                next_telegram_cursor = min(
                                    int(page.next_cursor), int(segment.oldest_message_id)
                                )
                            else:
                                next_telegram_cursor = page.next_cursor
                            await session.commit()
                        if segment_id is not None:
                            await self.semantic.rebuild_segment_by_id(segment_id)
                        if not page.has_more or not page.next_cursor:
                            remote_complete = True
                            remaining_cursor = None
                            break
                        telegram_cursor = next_telegram_cursor
                        remaining_cursor = str(telegram_cursor)
                        async with self.database.sessions() as session:
                            cache_range_covered = await _range_covered(
                                session, chat_id, requested_start, requested_end
                            )
                        if cache_range_covered:
                            remote_complete = True
                            remaining_cursor = None
                            break
                        if not saved:
                            break
                else:
                    # A global Ask is keyword-federated because Telegram has no semantic API.
                    queries = _query_variants(question)
                    remote: list[TelegramMessage] = []
                    try:
                        for query in queries:
                            remote.extend(
                                await self.gateway.remote_search(
                                    query,
                                    limit=max(1, max_scan // max(2, len(queries))),
                                )
                            )
                        deduped = list(
                            {
                                (item.peer_id, item.message_id): item for item in remote
                            }.values()
                        )
                        hit_budget = max(1, max_scan // 2)
                        hits = deduped[:hit_budget]
                        async with self.database.sessions() as session:
                            for item in hits:
                                saved = await upsert_message(session, item, "server_search")
                                if saved.id not in processed_ids:
                                    newly_available_ids.add(saved.id)
                                    remote_ids_this_step.add(saved.id)
                            await session.commit()
                        # Fetch a small best-effort context around top isolated hits. These
                        # messages are candidates only and deliberately do not extend a
                        # HistorySegment because an around-page is not continuous coverage.
                        for hit in hits:
                            remaining = max_scan - len(remote_ids_this_step)
                            if remaining <= 0:
                                break
                            context = await self.gateway.hydrate(
                                hit.peer_id,
                                limit=min(10, remaining),
                                around_message_id=hit.message_id,
                            )
                            async with self.database.sessions() as session:
                                for item in context.messages:
                                    saved = await upsert_message(session, item, "ask_scan")
                                    if saved.id not in processed_ids:
                                        newly_available_ids.add(saved.id)
                                        remote_ids_this_step.add(saved.id)
                                    if len(remote_ids_this_step) >= max_scan:
                                        break
                                await session.commit()
                    except Exception:
                        remote_unavailable = True
                        run_limitations.append(
                            "Telegram keyword/context search was unavailable; Ask used cached candidates"
                        )
                    remote_complete = False

                async with self.database.sessions() as session:
                    run = await session.get(AskRun, run_id)
                    if not run:
                        return
                    conditions = [Message.deleted_at.is_(None), Message.text.is_not(None)]
                    if chat_id is not None:
                        conditions.append(Message.chat_id == chat_id)
                    if requested_start is not None:
                        conditions.append(Message.sent_at >= requested_start)
                    if requested_end is not None:
                        conditions.append(Message.sent_at <= requested_end)
                    conditions.append(Message.id.not_in(processed_ids))
                    hybrid_limitations: list[str] = []
                    if chat_id is None:
                        hybrid_ids, hybrid_limitations = await self.semantic.hybrid_message_ids(
                            session,
                            question,
                            SearchFilters(start=requested_start, end=requested_end),
                            limit=max(max_scan * 2, 50),
                        )
                        relevant_ids = set(hybrid_ids) | newly_available_ids
                        if relevant_ids:
                            conditions.append(Message.id.in_(relevant_ids))
                        else:
                            conditions.append(Message.id == -1)
                    messages = list(
                        (
                            await session.execute(
                                select(Message, Chat.title)
                                .join(Chat, Chat.id == Message.chat_id)
                                .where(*conditions)
                                .order_by(Message.sent_at.desc())
                                .limit(max_scan + 1)
                            )
                        ).all()
                    )
                    has_more_local = len(messages) > max_scan
                    messages = messages[:max_scan]
                    if messages and chat_id is not None:
                        candidate_ids = {message.id for message, _title in messages}
                        ranked_ids, bounded_hybrid_limitations = (
                            await self.semantic.hybrid_message_ids(
                                session,
                                question,
                                SearchFilters(
                                    chat_id=chat_id,
                                    start=requested_start,
                                    end=requested_end,
                                ),
                                limit=len(messages),
                                candidate_message_ids=candidate_ids,
                            )
                        )
                        order = {message_id: index for index, message_id in enumerate(ranked_ids)}
                        messages.sort(key=lambda row: order.get(row[0].id, len(order)))
                        hybrid_limitations = list(
                            dict.fromkeys(
                                [*hybrid_limitations, *bounded_hybrid_limitations]
                            )
                        )
                    if has_more_local:
                        oldest = min(message.telegram_message_id for message, _title in messages)
                        remaining_cursor = f"local:{oldest}"
                    run.status = "answering"
                    await session.commit()

                findings: list[dict[str, Any]] = []
                prior_allowed = {f"message:{message_id}" for message_id in processed_ids}
                findings.extend(_validate_evidence(prior_findings, prior_allowed))
                current_versions = {
                    message.id: int(message.source_revision) for message, _title in messages
                }
                expected_revisions.update(current_versions)
                batches = _make_batches(
                    messages,
                    max_messages=min(
                        (run.llm_batch_messages if run else self.settings.llm_batch_messages),
                        100,
                    ),
                    max_tokens=min(8192, int(self.settings.llm_context_tokens * 0.6)),
                )
                for offset, batch in enumerate(batches):
                    batch_index = next_batch_index + offset
                    batch_message_ids = list(
                        dict.fromkeys(message.id for message, _title, _fragment in batch)
                    )
                    batch_revisions = {
                        str(message.id): int(message.source_revision)
                        for message, _title, _fragment in batch
                    }
                    batch_remote_ids = [
                        message_id
                        for message_id in batch_message_ids
                        if message_id in remote_ids_this_step
                    ]
                    async with self.database.sessions() as session:
                        batch_row = AskBatch(
                            run_id=run_id,
                            batch_index=batch_index,
                            status="running",
                            message_ids=batch_message_ids,
                            message_revisions=batch_revisions,
                            remote_message_ids=batch_remote_ids,
                            token_estimate=sum(
                                _token_estimate(fragment) for _message, _title, fragment in batch
                            ),
                            findings=[],
                        )
                        session.add(batch_row)
                        await session.commit()
                    ai_messages: list[AiMessage] = []
                    for message, title, fragment in batch:
                        evidence_id = f"message:{message.id}"
                        ai_messages.append(
                            AiMessage(
                                evidence_id=evidence_id,
                                text=fragment,
                                chat_title=title,
                                sender_name=message.sender_name,
                                sent_at=message.sent_at.isoformat(),
                            )
                        )
                    batch_findings = await self.active_model.findings(question, ai_messages)
                    batch_allowed = {f"message:{message.id}" for message, _, _ in batch}
                    batch_findings = _validate_evidence(batch_findings, batch_allowed)
                    findings.extend(batch_findings)
                    async with self.database.sessions() as session:
                        batch_row = await session.scalar(
                            select(AskBatch).where(
                                AskBatch.run_id == run_id,
                                AskBatch.batch_index == batch_index,
                            )
                        )
                        if batch_row is None:
                            batch_row = AskBatch(run_id=run_id, batch_index=batch_index)
                            session.add(batch_row)
                        current_run = await session.get(AskRun, run_id)
                        current_messages = list(
                            (
                                await session.scalars(
                                    select(Message).where(Message.id.in_(batch_message_ids))
                                )
                            ).all()
                        )
                        current_by_id = {
                            message.id: message for message in current_messages
                        }
                        stale_batch = (
                            current_run is None
                            or current_run.status == "stale"
                            or any(
                                message_id not in current_by_id
                                or current_by_id[message_id].deleted_at is not None
                                or current_by_id[message_id].source_revision
                                != int(batch_revisions[str(message_id)])
                                for message_id in batch_message_ids
                            )
                        )
                        if stale_batch:
                            batch_row.status = "stale"
                            batch_row.findings = []
                            if current_run is not None:
                                current_run.status = "stale"
                                current_run.answer = {}
                            await session.commit()
                            await self.events.publish(
                                run_id, "ask.stale", {"run_id": run_id}
                            )
                            return
                        batch_row.status = "complete"
                        batch_row.findings = batch_findings
                        await session.commit()
                    await self.events.publish(
                        run_id,
                        "ask.batch",
                        {
                            "run_id": run_id,
                            "batch_index": batch_index + 1,
                            "total": next_batch_index + len(batches),
                        },
                    )

                finding_allowed_ids = {
                    str(evidence_id)
                    for finding in findings
                    for evidence_id in finding.get("evidence_ids", [])
                }
                answer = await _bounded_synthesize(
                    self.active_model,
                    question,
                    findings,
                    max_tokens=min(8192, int(self.settings.llm_context_tokens * 0.6)),
                )
                answer["claims"] = _validate_claims(
                    answer.get("claims", []), finding_allowed_ids
                )
                if not answer["claims"]:
                    answer = {
                        "answer": "未找到足够信息。",
                        "claims": [],
                        "provider": "evidence-validation-fallback",
                    }
                referenced = {
                    evidence_id
                    for claim in answer["claims"]
                    for evidence_id in claim.get("evidence_ids", [])
                }
                async with self.database.sessions() as session:
                    run = await session.get(AskRun, run_id)
                    if not run:
                        return
                    current_rows = list(
                        (
                            await session.scalars(
                                select(Message).where(Message.id.in_(expected_revisions))
                            )
                        ).all()
                    ) if expected_revisions else []
                    current_by_id = {message.id: message for message in current_rows}
                    referenced_message_ids = {
                        int(value.split(":", 1)[1])
                        for value in finding_allowed_ids
                        if value.startswith("message:")
                    }
                    changed = [
                        message_id
                        for message_id in referenced_message_ids
                        if message_id not in current_by_id
                        or current_by_id[message_id].deleted_at is not None
                        or current_by_id[message_id].source_revision
                        != expected_revisions.get(message_id)
                    ]
                    if changed:
                        run.status = "stale"
                        run.answer = {}
                        coverage = dict(run.coverage or {})
                        coverage["complete"] = False
                        coverage["limitations"] = list(
                            dict.fromkeys(
                                [
                                    *(coverage.get("limitations") or []),
                                    "Messages changed while Ask was running; rerun to avoid stale evidence",
                                ]
                            )
                        )
                        run.coverage = coverage
                        stale_batches = list(
                            (
                                await session.scalars(
                                    select(AskBatch).where(AskBatch.run_id == run_id)
                                )
                            ).all()
                        )
                        for batch in stale_batches:
                            batch.status = "stale"
                            batch.findings = []
                        await session.commit()
                        await self.events.publish(
                            run_id, "ask.stale", {"run_id": run_id}
                        )
                        return
                    for evidence_id in referenced:
                        message = current_by_id.get(int(evidence_id.split(":", 1)[1]))
                        if not message:
                            continue
                        evidence = await session.scalar(
                            select(Evidence).where(
                                Evidence.run_id == run_id,
                                Evidence.message_id == message.id,
                            )
                        )
                        claim_ids = [
                            claim["id"]
                            for claim in answer["claims"]
                            if evidence_id in claim.get("evidence_ids", [])
                        ]
                        if evidence is None:
                            evidence = Evidence(
                                run_id=run_id,
                                message_id=message.id,
                                telegram_revision=message.source_revision,
                            )
                            session.add(evidence)
                        evidence.quote = (message.text or "")[:1000]
                        evidence.claim_ids = claim_ids
                        evidence.deleted = message.deleted_at is not None
                    selected_ids = {message.id for message, _title in messages}
                    all_processed_ids = processed_ids | selected_ids
                    processed_rows = list(
                        (
                            await session.scalars(
                                select(Message).where(Message.id.in_(all_processed_ids))
                            )
                        ).all()
                    ) if all_processed_ids else []
                    all_dates = [_as_utc(message.sent_at) for message in processed_rows]
                    cumulative_remote_ids = prior_remote_ids | (
                        selected_ids & remote_ids_this_step
                    )
                    complete = (
                        chat_id is not None
                        and remote_complete
                        and remaining_cursor is None
                        and not remote_unavailable
                    )
                    limitations = list(previous_coverage.limitations)
                    if chat_id is None:
                        limitations.append(
                            "Global Ask cannot discover uncached messages missed by Telegram keyword search"
                        )
                        limitations.append(
                            "Telegram keyword hits and nearby context are best-effort, not complete history coverage"
                        )
                    limitations.extend(run_limitations)
                    limitations.extend(hybrid_limitations)
                    if remaining_cursor:
                        limitations.append(
                            f"Scan stopped at {max_scan} messages; continue to scan older history"
                        )
                    run.answer = answer
                    run.scanned_messages = len(all_processed_ids)
                    run.remaining_cursor = remaining_cursor
                    run.status = (
                        "partial"
                        if remaining_cursor or (chat_id is not None and not complete)
                        else "complete"
                    )
                    run.coverage = Coverage(
                        mode="chat_range" if chat_id else "global_keyword",
                        complete=complete,
                        scanned_messages=run.scanned_messages,
                        cached_messages=max(
                            0, len(all_processed_ids) - len(cumulative_remote_ids)
                        ),
                        remote_messages=len(cumulative_remote_ids),
                        requested_time_range=TimeRange(
                            start=requested_start, end=requested_end
                        )
                        if requested_start or requested_end
                        else None,
                        actual_time_range=TimeRange(
                            start=min(all_dates), end=max(all_dates)
                        )
                        if all_dates
                        else None,
                        remaining_cursor=remaining_cursor,
                        limitations=list(dict.fromkeys(limitations)),
                    ).model_dump(mode="json")
                    await session.commit()
                await self.events.publish(run_id, "ask.complete", {"run_id": run_id})
            except Exception as exc:
                async with self.database.sessions() as session:
                    run = await session.get(AskRun, run_id)
                    if run:
                        run.status = "failed"
                        run.error = _safe_error(exc)
                        await session.commit()
                await self.events.publish(run_id, "ask.failed", {"run_id": run_id})

    async def get(self, run_id: str) -> AskRunView:
        async with self.database.sessions() as session:
            run = await session.get(AskRun, run_id)
            if not run:
                raise LookupError("ask run not found")
            rows = list(
                (
                    await session.execute(
                        select(Evidence, Message, Chat.title)
                        .join(Message, Message.id == Evidence.message_id)
                        .join(Chat, Chat.id == Message.chat_id)
                        .where(Evidence.run_id == run_id)
                        .order_by(Message.sent_at.desc())
                    )
                ).all()
            )
            return AskRunView(
                id=run.id,
                question=run.question,
                status=run.status,
                answer=run.answer or {},
                coverage=Coverage.model_validate(run.coverage),
                evidence=[
                    EvidenceView(
                        id=evidence.id,
                        message_id=message.id,
                        quote=evidence.quote,
                        claim_ids=evidence.claim_ids,
                        deleted=evidence.deleted or message.deleted_at is not None,
                        telegram_revision=evidence.telegram_revision,
                        message=_message_view(message, title),
                    )
                    for evidence, message, title in rows
                ],
                error=run.error,
            )


class TodayService:
    def __init__(
        self,
        database: Database,
        gateway: TelegramGateway,
        model: ChatModel,
        semantic: SemanticIndexService,
        *,
        ai_enabled: bool = False,
    ) -> None:
        self.database = database
        self.gateway = gateway
        self.model = model
        self.semantic = semantic
        self.ai_enabled = ai_enabled
        self._refreshed_dates: set[str] = set()
        self._lock = asyncio.Lock()
        self._refresh_status: dict[str, tuple[bool, str | None]] = {}

    def set_ai_enabled(self, enabled: bool) -> None:
        self.ai_enabled = bool(enabled)

    async def build(self, day: date | None = None) -> dict[str, Any]:
        target = day or datetime.now().astimezone().date()
        start_local = datetime.combine(target, time.min).astimezone(timezone.utc)
        end_local = datetime.combine(target, time.max).astimezone(timezone.utc)
        ui = await _runtime_ui(self.database)
        include_muted = bool(ui.get("today_include_muted", False))
        include_archived = bool(ui.get("today_include_archived", False))
        today_sources = {int(value) for value in (ui.get("today_sources") or [])}
        refresh_limit_hit, refresh_limitation = await self._refresh_window(
            target,
            start_local,
            include_muted=include_muted,
            include_archived=include_archived,
            today_sources=today_sources,
        )
        sections: dict[str, list[dict[str, Any]]] = {
            "needs_reply": [],
            "important_updates": [],
            "files_links": [],
            "topics": [],
        }
        async with self.database.sessions() as session:
            rows = list(
                (
                    await session.execute(
                        select(Message, Chat)
                        .join(Chat, Chat.id == Message.chat_id)
                        .where(
                            Message.sent_at >= start_local,
                            Message.sent_at <= end_local,
                            Message.deleted_at.is_(None),
                            Chat.bot.is_(False),
                        )
                        .order_by(Message.sent_at.desc())
                        .limit(5000)
                    )
                ).all()
            )
            direct_needing_reply: set[int] = set()
            latest_by_chat: dict[int, Message] = {}
            message_by_tg_id = {
                (message.chat_id, message.telegram_message_id): message
                for message, _chat in rows
            }
            for message, chat in rows:
                latest_by_chat.setdefault(chat.id, message)
            for message, chat in rows:
                if (chat.muted and not include_muted) or (
                    chat.archived and not include_archived
                ):
                    continue
                item = _today_payload(message, chat)
                latest = latest_by_chat[chat.id]
                replied_to_self = bool(
                    latest.reply_to_message_id
                    and (
                        referenced := message_by_tg_id.get(
                            (chat.id, latest.reply_to_message_id)
                        )
                    )
                    and referenced.outgoing
                )
                if message.id == latest.id and not latest.outgoing and (
                    chat.kind == "private" or latest.mentioned or replied_to_self
                ):
                    if chat.id not in direct_needing_reply:
                        sections["needs_reply"].append(item)
                        direct_needing_reply.add(chat.id)
                important_source = (
                    chat.id in today_sources
                    if today_sources
                    else (chat.today_enabled or chat.pinned)
                )
                if important_source:
                    sections["important_updates"].append(item)
                if message.media_kind or _contains_link(message.text or ""):
                    sections["files_links"].append(item)
            if self.ai_enabled:
                sections["topics"] = await self._build_topics(rows)
            complete = len(rows) < 5000 and not refresh_limit_hit and refresh_limitation is None
            await session.execute(delete(TodayItem).where(TodayItem.local_date == target.isoformat()))
            for section, items in sections.items():
                for index, item in enumerate(items[:100]):
                    session.add(
                        TodayItem(
                            local_date=target.isoformat(),
                            section=section,
                            message_id=item["message"]["id"],
                            chat_id=item["message"]["chat_id"],
                            rank=float(100 - index),
                            title=item["message"]["chat_title"],
                            summary=item["message"]["text"] or "",
                        )
                    )
            await session.commit()
        section_titles = {
            "needs_reply": "Needs Reply",
            "important_updates": "Important Updates",
            "files_links": "Files & Links",
            "topics": "Topics",
        }
        return {
            "date": target.isoformat(),
            "sections": [
                {
                    "key": key,
                    "title": section_titles[key],
                    "items": [_flatten_today_item(item) for item in items],
                }
                for key, items in sections.items()
            ],
            "coverage": Coverage(
                mode="today_window",
                complete=complete,
                scanned_messages=len(rows),
                cached_messages=len(rows),
                limitations=(
                    []
                    if complete
                    else [
                        refresh_limitation
                        or "Today window is capped at 5000 messages"
                    ]
                ),
            ).model_dump(mode="json"),
        }

    async def _refresh_window(
        self,
        target: date,
        start_utc: datetime,
        *,
        include_muted: bool = False,
        include_archived: bool = False,
        today_sources: set[int] | None = None,
    ) -> tuple[bool, str | None]:
        """Once per process/day, hydrate active eligible chats down to the local-day boundary."""
        key = (
            f"{target.isoformat()}:{int(include_muted)}:{int(include_archived)}:"
            f"{','.join(map(str, sorted(today_sources or set())))}"
        )
        if key in self._refreshed_dates:
            return self._refresh_status.get(key, (False, None))
        async with self._lock:
            if key in self._refreshed_dates:
                return self._refresh_status.get(key, (False, None))
            status = await self.gateway.status()
            if not status.authorized:
                return False, "Telegram is unavailable; Today shows cached messages only"
            try:
                # One extra item distinguishes an exhaustive list from the configured
                # 200-dialog processing cap without hydrating the overflow.
                dialog_candidates = await self.gateway.list_dialogs(limit=201)
                dialogs_truncated = len(dialog_candidates) > 200
                dialogs = dialog_candidates[:200]
            except Exception:
                return False, "Telegram is unavailable; Today shows cached messages only"
            total = 0
            limit_hit = dialogs_truncated
            refresh_errors = 0
            async with self.database.sessions() as session:
                chat_map: dict[int, Chat] = {}
                for dialog in dialogs:
                    chat = await upsert_chat(session, dialog)
                    if not chat.today_enabled and dialog.pinned and not dialog.muted and not dialog.archived:
                        chat.today_enabled = True
                    chat_map[dialog.peer_id] = chat
                await session.commit()
            for dialog in dialogs:
                if total >= 5000:
                    limit_hit = True
                    break
                chat = chat_map.get(dialog.peer_id)
                if dialog.bot or (dialog.muted and not include_muted) or (
                    dialog.archived and not include_archived
                ):
                    continue
                if today_sources and chat and chat.kind != "private" and chat.id not in today_sources:
                    continue
                if dialog.last_message_at and dialog.last_message_at < start_utc:
                    continue
                cursor: int | None = None
                while total < 5000:
                    try:
                        page = await self.gateway.hydrate(
                            dialog.peer_id,
                            limit=min(200, 5000 - total),
                            before_message_id=cursor,
                        )
                    except Exception:
                        # One inaccessible/deleted/flood-waiting dialog must not turn a
                        # useful cache-only Today response into a 500 for every chat.
                        refresh_errors += 1
                        break
                    in_window = [item for item in page.messages if item.sent_at >= start_utc]
                    async with self.database.sessions() as session:
                        chat = await session.scalar(
                            select(Chat).where(Chat.peer_id == dialog.peer_id)
                        )
                        saved = [
                            await upsert_message(session, item, "today_window")
                            for item in in_window
                        ]
                        if chat and saved:
                            segment = await add_history_segment(
                                session,
                                chat.id,
                                saved,
                                source="today_window",
                                reaches_latest=cursor is None,
                                reaches_oldest=(
                                    page.reaches_oldest
                                    and len(in_window) == len(page.messages)
                                ),
                                bridge_message_id=cursor,
                            )
                            segment_id = segment.id if segment else None
                        else:
                            segment_id = None
                        await session.commit()
                    if segment_id is not None:
                        await self.semantic.rebuild_segment_by_id(segment_id)
                    total += len(in_window)
                    if (
                        not page.has_more
                        or not page.next_cursor
                        or not page.messages
                        or min(item.sent_at for item in page.messages) < start_utc
                    ):
                        break
                    cursor = page.next_cursor
            self._refreshed_dates.add(key)
            limitations: list[str] = []
            if dialogs_truncated:
                limitations.append("Today refresh is limited to the first 200 Telegram dialogs")
            if refresh_errors:
                limitations.append(
                    f"Telegram refresh failed for {refresh_errors} chat(s); cached items are still shown"
                )
            limitation = "; ".join(limitations) or None
            self._refresh_status[key] = (limit_hit or bool(refresh_errors), limitation)
            return limit_hit or bool(refresh_errors), limitation

    async def _build_topics(
        self, rows: list[tuple[Message, Chat]]
    ) -> list[dict[str, Any]]:
        """Generate a small cited topic list from bounded batches, never the whole archive."""
        candidates = [(message, chat) for message, chat in rows if message.text][:100]
        if not candidates:
            return []
        findings: list[dict[str, Any]] = []
        message_map = {f"message:{message.id}": (message, chat) for message, chat in candidates}
        batch: list[AiMessage] = []
        tokens = 0
        token_cap = 4096
        batches: list[list[AiMessage]] = []
        for message, chat in candidates:
            for fragment in _split_for_tokens(message.text or "", token_cap):
                estimate = _token_estimate(fragment)
                if batch and (len(batch) >= 50 or tokens + estimate > token_cap):
                    batches.append(batch)
                    batch, tokens = [], 0
                batch.append(
                    AiMessage(
                        evidence_id=f"message:{message.id}",
                        text=fragment,
                        chat_title=chat.title,
                        sender_name=message.sender_name,
                        sent_at=message.sent_at.isoformat(),
                    )
                )
                tokens += estimate
        if batch:
            batches.append(batch)
        for ai_batch in batches:
            allowed = {item.evidence_id for item in ai_batch}
            batch_findings = await self.model.findings(
                "提取今天最重要的主题，合并重复事项，每条主题必须引用证据。", ai_batch
            )
            findings.extend(_validate_evidence(batch_findings, allowed))
        topics: list[dict[str, Any]] = []
        used_messages: set[int] = set()
        for finding in findings:
            evidence_id = next(iter(finding.get("evidence_ids", [])), None)
            source = message_map.get(evidence_id)
            if not source or source[0].id in used_messages:
                continue
            message, chat = source
            used_messages.add(message.id)
            topics.append(
                {
                    **_today_payload(message, chat),
                    "reason": "ai_topic",
                    "topic_title": str(finding.get("text") or message.text or "")[:160],
                    "topic_summary": str(finding.get("text") or "")[:500],
                }
            )
            if len(topics) >= 5:
                break
        return topics


def _query_variants(question: str) -> list[str]:
    terms = re.findall(r"[\w\u4e00-\u9fff]+", question)
    meaningful = [item for item in terms if len(item) >= 2]
    variants = [question.strip(), *meaningful[:2]]
    return list(dict.fromkeys(value for value in variants if value))[:3]


async def _range_covered(
    session,
    chat_id: int,
    start: datetime | None,
    end: datetime | None,
) -> bool:
    """Return true only when one verified continuous segment covers the requested range."""
    if start is None and end is None:
        return False
    segments = list(
        (
            await session.scalars(
                select(HistorySegment).where(HistorySegment.chat_id == chat_id)
            )
        ).all()
    )
    for segment in segments:
        segment_oldest = _as_utc(segment.oldest_at)
        segment_newest = _as_utc(segment.newest_at)
        requested_start = _as_utc(start)
        requested_end = _as_utc(end)
        # A missing boundary means "to the Telegram edge", not "do not care".
        # Thus start-only requests must reach latest and end-only requests must
        # reach oldest; otherwise an arbitrary middle segment could claim complete.
        covers_start = (
            segment.reaches_oldest
            if requested_start is None
            else segment.reaches_oldest
            or (segment_oldest is not None and segment_oldest <= requested_start)
        )
        covers_end = (
            segment.reaches_latest
            if requested_end is None
            else segment.reaches_latest
            or (segment_newest is not None and segment_newest >= requested_end)
        )
        if covers_start and covers_end:
            return True
    return False


async def _initial_history_cursor(
    session,
    chat_id: int,
    start: datetime | None,
    end: datetime | None,
) -> int | None:
    """Start immediately below the newest useful verified segment.

    This is the minimal gap planner supported by Telegram's message-ID cursor: it
    avoids paying the scan budget for a cached latest page and walks into the first
    missing interval. A date-only offset is intentionally not guessed.
    """
    segments = list(
        (
            await session.scalars(
                select(HistorySegment)
                .where(HistorySegment.chat_id == chat_id)
                .order_by(HistorySegment.newest_at.desc(), HistorySegment.newest_message_id.desc())
            )
        ).all()
    )
    requested_end = _as_utc(end)
    for segment in segments:
        oldest_at = _as_utc(segment.oldest_at)
        newest_at = _as_utc(segment.newest_at)
        if requested_end is None:
            if segment.reaches_latest:
                return int(segment.oldest_message_id)
            continue
        if newest_at is not None and newest_at >= requested_end and (
            segment.reaches_latest
            or oldest_at is None
            or oldest_at <= requested_end
        ):
            return int(segment.oldest_message_id)
    return None


def _make_batches(
    rows: list[tuple[Message, str]], *, max_messages: int, max_tokens: int
) -> list[list[tuple[Message, str, str]]]:
    batches: list[list[tuple[Message, str, str]]] = []
    current: list[tuple[Message, str, str]] = []
    tokens = 0
    unique_ids: set[int] = set()
    for message, title in rows:
        fragments = _split_for_tokens(message.text or "", max_tokens)
        for fragment in fragments:
            estimated = _token_estimate(fragment)
            would_add_message = message.id not in unique_ids
            if current and (
                (would_add_message and len(unique_ids) >= max_messages)
                or tokens + estimated > max_tokens
            ):
                batches.append(current)
                current, tokens, unique_ids = [], 0, set()
            current.append((message, title, fragment))
            unique_ids.add(message.id)
            tokens += estimated
    if current:
        batches.append(current)
    return batches


def _split_for_tokens(value: str, max_tokens: int) -> list[str]:
    if _token_estimate(value) <= max_tokens:
        return [value]
    # Estimator is UTF-8 bytes / 4, so byte-bound fragments keep the hard cap.
    max_bytes = max_tokens * 4
    encoded = value.encode("utf-8")
    fragments: list[str] = []
    offset = 0
    while offset < len(encoded):
        end = min(len(encoded), offset + max_bytes)
        while end > offset:
            try:
                fragment = encoded[offset:end].decode("utf-8")
                break
            except UnicodeDecodeError:
                end -= 1
        if end == offset:
            end = min(len(encoded), offset + 1)
            fragment = encoded[offset:end].decode("utf-8", errors="ignore")
        fragments.append(fragment)
        offset = end
    return fragments


def _token_estimate(value: str) -> int:
    return max(1, (len(value.encode("utf-8")) + 3) // 4)


async def _bounded_synthesize(
    model: ChatModel,
    question: str,
    findings: list[dict[str, Any]],
    *,
    max_tokens: int,
) -> dict[str, Any]:
    """Hierarchically reduce findings while bounding every synthesis request."""
    if not findings:
        return {"answer": "未找到足够信息。", "claims": []}
    available = max(64, max_tokens - _token_estimate(question) - 64)
    current = _normalize_findings_for_budget(findings, available)
    for _round in range(8):
        groups = _pack_findings(current, available)
        if len(groups) == 1:
            return await model.synthesize(question, groups[0])
        reduced: list[dict[str, Any]] = []
        for group in groups:
            partial = await model.synthesize(question, group)
            allowed = {
                str(evidence_id)
                for finding in group
                for evidence_id in finding.get("evidence_ids", [])
            }
            for claim in _validate_claims(partial.get("claims", []), allowed):
                reduced.append(
                    {
                        "text": claim["text"],
                        "evidence_ids": claim["evidence_ids"],
                    }
                )
        if not reduced:
            return {"answer": "未找到足够信息。", "claims": []}
        current = _normalize_findings_for_budget(reduced, available)
    # Defensive convergence bound for a provider that returns one equally-long
    # claim for every input finding.
    final_group = _pack_findings(current, available)[0]
    return await model.synthesize(question, final_group)


def _normalize_findings_for_budget(
    findings: list[dict[str, Any]], max_tokens: int
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    text_budget = max(16, max_tokens // 2)
    for finding in findings:
        ids = list(dict.fromkeys(str(value) for value in finding.get("evidence_ids", [])))
        if not ids:
            continue
        fragments = _split_for_tokens(str(finding.get("text") or ""), text_budget)
        for fragment in fragments:
            normalized.append({"text": fragment, "evidence_ids": ids})
    return normalized


def _pack_findings(
    findings: list[dict[str, Any]], max_tokens: int
) -> list[list[dict[str, Any]]]:
    groups: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    tokens = 0
    for finding in findings:
        estimate = _token_estimate(json.dumps(finding, ensure_ascii=False))
        if current and tokens + estimate > max_tokens:
            groups.append(current)
            current, tokens = [], 0
        current.append(finding)
        tokens += estimate
    if current:
        groups.append(current)
    return groups or [[]]


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _safe_error(exc: Exception) -> str:
    """Persist an actionable category without provider URLs, tokens, or message text."""
    return f"{type(exc).__name__}: operation failed"


def _validate_evidence(
    findings: list[dict[str, Any]], allowed_ids: set[str]
) -> list[dict[str, Any]]:
    valid = []
    for finding in findings:
        ids = [str(item) for item in finding.get("evidence_ids", []) if str(item) in allowed_ids]
        if ids:
            valid.append({**finding, "evidence_ids": ids})
    return valid


def _validate_claims(
    claims: list[dict[str, Any]], allowed_ids: set[str]
) -> list[dict[str, Any]]:
    valid = []
    for index, claim in enumerate(claims):
        ids = [str(item) for item in claim.get("evidence_ids", []) if str(item) in allowed_ids]
        if ids:
            valid.append(
                {
                    "id": str(claim.get("id") or f"claim-{index + 1}"),
                    "text": str(claim.get("text") or ""),
                    "evidence_ids": ids,
                }
            )
    return valid


def _message_matches(message: Message, filters: SearchFilters) -> bool:
    attachment_matches = True
    if filters.attachment_type:
        category = filters.attachment_type.casefold()
        if category == "image":
            attachment_matches = message.media_kind in {"photo", "image", "sticker"}
        elif category == "file":
            attachment_matches = bool(
                message.media_kind
                and message.media_kind not in {"photo", "image", "sticker"}
            )
        elif category == "link":
            attachment_matches = _contains_link(message.text or "")
        else:
            attachment_matches = message.media_kind == filters.attachment_type
    return not (
        (filters.chat_id is not None and message.chat_id != filters.chat_id)
        or (filters.sender_id is not None and message.sender_id != filters.sender_id)
        or (filters.start is not None and message.sent_at < filters.start)
        or (filters.end is not None and message.sent_at > filters.end)
        or not attachment_matches
    )


def _range_for_telegram(messages: list[TelegramMessage]) -> TimeRange | None:
    dates = [message.sent_at for message in messages]
    return TimeRange(start=min(dates), end=max(dates)) if dates else None


def _contains_link(value: str) -> bool:
    return bool(re.search(r"https?://|www\.", value, flags=re.IGNORECASE))


def _today_payload(message: Message, chat: Chat) -> dict[str, Any]:
    return {
        "message": _message_view(message, chat.title).model_dump(mode="json"),
        "reason": "mention" if message.mentioned else (
            "attachment" if message.media_kind else "recent"
        ),
    }


def _flatten_today_item(item: dict[str, Any]) -> dict[str, Any]:
    message = item["message"]
    media = message.get("media") or {}
    return {
        "id": f"message:{message['id']}",
        "title": item.get("topic_title")
        or message.get("text")
        or message.get("chat_title")
        or "Message",
        "summary": item.get("topic_summary") or message.get("text") or "",
        "chat_id": message["chat_id"],
        "chat_title": message.get("chat_title") or "",
        "sender_name": message.get("sender_name"),
        "sent_at": message["sent_at"],
        "message_id": message["id"],
        "telegram_message_id": message["telegram_message_id"],
        "attachment": media if message.get("media_kind") else None,
        "reason": item.get("reason"),
    }
