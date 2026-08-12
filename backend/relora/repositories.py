from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import and_, delete, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from .models import (
    Attachment,
    AskBatch,
    AskRun,
    Chat,
    Evidence,
    HistorySegment,
    Message,
    MessageSource,
    SearchResult,
    SemanticChunk,
    TodayItem,
    Tombstone,
)
from .schemas import Coverage, MessageView, SearchFilters, TimeRange
from .telegram import TelegramDialog, TelegramMessage


ACCOUNT_ID = "default"
VALID_MESSAGE_SOURCES = {
    "live_update",
    "history_page",
    "server_search",
    "ask_scan",
    "today_window",
}


async def upsert_chat(
    session: AsyncSession, dialog: TelegramDialog, *, account_id: str = ACCOUNT_ID
) -> Chat:
    chat = await session.scalar(
        select(Chat).where(Chat.account_id == account_id, Chat.peer_id == dialog.peer_id)
    )
    if chat is None:
        chat = Chat(account_id=account_id, peer_id=dialog.peer_id)
        session.add(chat)
    chat.kind = dialog.kind
    chat.title = dialog.title
    chat.username = dialog.username
    chat.access_hash = dialog.access_hash
    chat.pinned = dialog.pinned
    chat.muted = dialog.muted
    chat.archived = dialog.archived
    chat.bot = dialog.bot
    chat.unread_count = dialog.unread_count
    chat.top_message_id = dialog.top_message_id
    chat.last_message_at = dialog.last_message_at
    await session.flush()
    return chat


async def get_or_create_chat(
    session: AsyncSession, peer_id: int, *, account_id: str = ACCOUNT_ID
) -> Chat:
    chat = await session.scalar(
        select(Chat).where(Chat.account_id == account_id, Chat.peer_id == peer_id)
    )
    if chat is None:
        chat = Chat(
            account_id=account_id,
            peer_id=peer_id,
            kind="unknown",
            title=str(peer_id),
        )
        session.add(chat)
        await session.flush()
    return chat


async def upsert_message(
    session: AsyncSession,
    item: TelegramMessage,
    source: str,
    *,
    account_id: str = ACCOUNT_ID,
) -> Message:
    if source not in VALID_MESSAGE_SOURCES:
        raise ValueError(f"unknown message source: {source}")
    chat = await get_or_create_chat(session, item.peer_id, account_id=account_id)
    tombstone_peer = Tombstone.peer_id == item.peer_id
    if chat.kind in {"private", "group"}:
        tombstone_peer = or_(tombstone_peer, Tombstone.peer_id.is_(None))
    tombstone = await session.scalar(
        select(Tombstone).where(
            Tombstone.account_id == account_id,
            tombstone_peer,
            Tombstone.telegram_message_id == item.message_id,
        )
    )
    message = await session.scalar(
        select(Message)
        .options(selectinload(Message.sources))
        .where(
            Message.account_id == account_id,
            Message.peer_id == item.peer_id,
            Message.telegram_message_id == item.message_id,
        )
    )
    if message is None:
        message = Message(
            account_id=account_id,
            chat_id=chat.id,
            peer_id=item.peer_id,
            telegram_message_id=item.message_id,
            sent_at=item.sent_at,
        )
        session.add(message)
        await session.flush()
    elif tombstone is None:
        old_fingerprint = _message_fingerprint(message)
        new_fingerprint = _telegram_fingerprint(item)
        if old_fingerprint != new_fingerprint:
            message.source_revision += 1
            await _delete_chunks_for_message(
                session, message.chat_id, message.telegram_message_id
            )
            await session.execute(
                Evidence.__table__.update()
                .where(Evidence.message_id == message.id)
                .values(deleted=True, quote="")
            )
            await _invalidate_ask_runs(session, message.id)
            await session.execute(delete(TodayItem).where(TodayItem.message_id == message.id))
            media_replaced = (
                message.media_kind != item.media_kind
                or _normalized_media(message.media) != _normalized_media(item.media)
            )
            if media_replaced:
                await _reset_attachment_metadata(
                    session, message.id, remove=not bool(item.media_kind)
                )

    if tombstone is not None:
        # Message identifiers are never reused. A delayed page/search job must not resurrect
        # content after a confirmed upstream deletion.
        message.text = None
        message.media = {}
        message.media_kind = None
        message.deleted_at = tombstone.deleted_at
        await session.flush()
        await _sync_fts(session, message, chat.title)
        return message

    message.sender_id = item.sender_id
    message.sender_name = item.sender_name
    message.text = item.text
    message.sent_at = item.sent_at
    message.edited_at = item.edited_at
    message.reply_to_message_id = item.reply_to_message_id
    message.grouped_id = item.grouped_id
    message.outgoing = item.outgoing
    message.mentioned = item.mentioned
    message.media_kind = item.media_kind
    message.media = item.media
    message.deleted_at = None
    current_last = _aware(chat.last_message_at)
    incoming = _aware(item.sent_at)
    chat.last_message_at = max(
        (value for value in (current_last, incoming) if value is not None),
        default=incoming,
    )
    if chat.top_message_id is None or item.message_id > chat.top_message_id:
        chat.top_message_id = item.message_id

    source_exists = await session.scalar(
        select(MessageSource.id).where(
            MessageSource.message_id == message.id,
            MessageSource.source == source,
        )
    )
    if source_exists is None:
        session.add(MessageSource(message_id=message.id, source=source))
    await session.flush()
    await _sync_fts(session, message, chat.title)
    await _sync_attachment_metadata(session, message, item)
    return message


async def _sync_fts(session: AsyncSession, message: Message, chat_title: str) -> None:
    await session.execute(
        text("DELETE FROM messages_fts WHERE message_id = :message_id"),
        {"message_id": str(message.id)},
    )
    if message.deleted_at is None and (message.text or message.sender_name or chat_title):
        await session.execute(
            text(
                "INSERT INTO messages_fts(message_id, body, sender_name, chat_title) "
                "VALUES (:message_id, :body, :sender_name, :chat_title)"
            ),
            {
                "message_id": str(message.id),
                "body": message.text or "",
                "sender_name": message.sender_name or "",
                "chat_title": chat_title,
            },
        )


async def _sync_attachment_metadata(
    session: AsyncSession, message: Message, item: TelegramMessage
) -> None:
    if not item.media_kind:
        return
    existing = await session.scalar(select(Attachment).where(Attachment.message_id == message.id))
    if existing is None:
        existing = Attachment(message_id=message.id, kind=item.media_kind)
        session.add(existing)
    existing.kind = item.media_kind
    existing.file_name = item.media.get("name")
    existing.mime_type = item.media.get("mime_type")
    existing.size_bytes = item.media.get("size")
    value = item.media.get("id")
    existing.telegram_file_id = str(value) if value is not None else None
    await session.flush()
    message.media = {
        **(item.media or {}),
        "id": existing.id,
        "local_attachment_id": existing.id,
        "telegram_file_id": existing.telegram_file_id,
        "kind": existing.kind,
        "name": existing.file_name,
        "mime_type": existing.mime_type,
        "size": existing.size_bytes,
        "cached": existing.cached,
    }


async def _reset_attachment_metadata(
    session: AsyncSession, message_id: int, *, remove: bool
) -> None:
    attachments = list(
        (
            await session.scalars(
                select(Attachment).where(Attachment.message_id == message_id)
            )
        ).all()
    )
    for attachment in attachments:
        # A replaced Telegram file is no longer a valid representation of the
        # message. Remove the bytes before deleting its local identity so stale UI
        # links cannot serve the old content.
        if attachment.local_path:
            try:
                Path(attachment.local_path).unlink(missing_ok=True)
            except OSError:
                pass
        if remove:
            await session.delete(attachment)
        else:
            # Preserve the local attachment identity for the edited message while
            # making the old cache unservable. The subsequent metadata sync replaces
            # the upstream file identity and presentation fields atomically.
            attachment.cached = False
            attachment.local_path = None
            attachment.last_accessed_at = None
            attachment.file_reference = None
            attachment.telegram_file_id = None
            attachment.size_bytes = None


async def mark_deleted(
    session: AsyncSession,
    telegram_message_id: int,
    peer_id: int | None,
    *,
    account_id: str = ACCOUNT_ID,
) -> list[str]:
    condition = and_(
        Message.account_id == account_id,
        Message.telegram_message_id == telegram_message_id,
    )
    if peer_id is not None:
        condition = and_(condition, Message.peer_id == peer_id)
    query = select(Message).options(selectinload(Message.attachments)).where(condition)
    if peer_id is None:
        # Telegram omits the peer for the common private/basic-group message box.
        # Channel message IDs are per-channel and must never be guessed from the ID alone.
        query = query.join(Chat, Chat.id == Message.chat_id).where(Chat.kind != "channel")
    messages = list((await session.scalars(query)).all())
    cached_paths: list[str] = []
    now = datetime.now(timezone.utc)
    for message in messages:
        cached_paths.extend(a.local_path for a in message.attachments if a.local_path)
        await session.execute(
            text("DELETE FROM messages_fts WHERE message_id = :message_id"),
            {"message_id": str(message.id)},
        )
        await session.execute(delete(Attachment).where(Attachment.message_id == message.id))
        await _delete_chunks_for_message(
            session, message.chat_id, message.telegram_message_id
        )
        await session.execute(
            Evidence.__table__.update()
            .where(Evidence.message_id == message.id)
            .values(deleted=True, quote="")
        )
        await _invalidate_ask_runs(session, message.id)
        await session.execute(delete(TodayItem).where(TodayItem.message_id == message.id))
        message.text = None
        message.media = {}
        message.media_kind = None
        message.deleted_at = now
        message.source_revision += 1
        await _upsert_tombstone(
            session, account_id, message.peer_id, telegram_message_id, now
        )
    if not messages:
        await _upsert_tombstone(session, account_id, peer_id, telegram_message_id, now)
    return cached_paths


async def _delete_chunks_for_message(
    session: AsyncSession, chat_id: int, telegram_message_id: int
) -> None:
    condition = and_(
        SemanticChunk.chat_id == chat_id,
        SemanticChunk.first_message_id <= telegram_message_id,
        SemanticChunk.last_message_id >= telegram_message_id,
    )
    chunk_ids = list((await session.scalars(select(SemanticChunk.id).where(condition))).all())
    for chunk_id in chunk_ids:
        try:
            await session.execute(
                text("DELETE FROM semantic_vectors WHERE chunk_id = :chunk_id"),
                {"chunk_id": chunk_id},
            )
        except Exception:
            # sqlite-vec is optional; the canonical chunk row is still removed below.
            pass
    if chunk_ids:
        await session.execute(delete(SemanticChunk).where(SemanticChunk.id.in_(chunk_ids)))


async def _invalidate_ask_runs(session: AsyncSession, message_id: int) -> None:
    run_ids = set(
        (
            await session.scalars(
                select(Evidence.run_id).where(Evidence.message_id == message_id)
            )
        ).all()
    )
    # During an LLM call revisions are persisted on the batch before Evidence exists.
    # Editing/deleting/clearing that message must invalidate those in-flight results too.
    batches_with_message = list((await session.scalars(select(AskBatch))).all())
    run_ids.update(
        batch.run_id
        for batch in batches_with_message
        if message_id in {int(value) for value in (batch.message_ids or [])}
    )
    if not run_ids:
        return
    runs = list((await session.scalars(select(AskRun).where(AskRun.id.in_(run_ids)))).all())
    for run in runs:
        run.status = "stale"
        run.answer = {}
        coverage = dict(run.coverage or {})
        limitations = list(coverage.get("limitations") or [])
        notice = "Source messages changed or were deleted; rerun Ask"
        if notice not in limitations:
            limitations.append(notice)
        coverage["complete"] = False
        coverage["limitations"] = limitations
        run.coverage = coverage
    batches = list(
        (await session.scalars(select(AskBatch).where(AskBatch.run_id.in_(run_ids)))).all()
    )
    for batch in batches:
        batch.findings = []
        batch.status = "stale"


async def _upsert_tombstone(
    session: AsyncSession,
    account_id: str,
    peer_id: int | None,
    message_id: int,
    when: datetime,
) -> None:
    existing = await session.scalar(
        select(Tombstone).where(
            Tombstone.account_id == account_id,
            Tombstone.peer_id == peer_id,
            Tombstone.telegram_message_id == message_id,
        )
    )
    if existing:
        existing.deleted_at = when
    else:
        session.add(
            Tombstone(
                account_id=account_id,
                peer_id=peer_id,
                telegram_message_id=message_id,
                deleted_at=when,
            )
        )


async def add_history_segment(
    session: AsyncSession,
    chat_id: int,
    messages: list[Message],
    *,
    source: str = "history_page",
    reaches_latest: bool = False,
    reaches_oldest: bool = False,
    bridge_message_id: int | None = None,
    account_id: str = ACCOUNT_ID,
) -> HistorySegment | None:
    """Record and merge a page known to be continuous in Telegram pagination order.

    Search hits must never call this function. `bridge_message_id` is the offset used to
    fetch the page; it joins pages even where deleted Telegram IDs create numeric gaps.
    """
    if source not in {"history_page", "ask_scan", "today_window"}:
        raise ValueError("isolated message sources cannot extend history coverage")
    if not messages:
        return None
    oldest = min(messages, key=lambda m: m.telegram_message_id)
    newest = max(messages, key=lambda m: m.telegram_message_id)
    segments = list(
        (
            await session.scalars(
                select(HistorySegment).where(
                    HistorySegment.account_id == account_id,
                    HistorySegment.chat_id == chat_id,
                )
            )
        ).all()
    )
    mergeable: list[HistorySegment] = []
    for segment in segments:
        # Numeric adjacency is not proof of continuity: Telegram IDs naturally contain gaps.
        overlaps = not (
            newest.telegram_message_id < segment.oldest_message_id
            or oldest.telegram_message_id > segment.newest_message_id
        )
        bridged = bridge_message_id is not None and bridge_message_id in {
            segment.oldest_message_id,
            segment.newest_message_id,
        }
        if overlaps or bridged:
            mergeable.append(segment)

    if mergeable:
        result = mergeable[0]
        result.oldest_message_id = min(
            oldest.telegram_message_id, *(item.oldest_message_id for item in mergeable)
        )
        result.newest_message_id = max(
            newest.telegram_message_id, *(item.newest_message_id for item in mergeable)
        )
        dates_old = [
            value
            for value in (
                _aware(oldest.sent_at),
                *(_aware(item.oldest_at) for item in mergeable if item.oldest_at),
            )
            if value is not None
        ]
        dates_new = [
            value
            for value in (
                _aware(newest.sent_at),
                *(_aware(item.newest_at) for item in mergeable if item.newest_at),
            )
            if value is not None
        ]
        result.oldest_at = min(dates_old)
        result.newest_at = max(dates_new)
        result.reaches_latest = reaches_latest or any(item.reaches_latest for item in mergeable)
        result.reaches_oldest = reaches_oldest or any(item.reaches_oldest for item in mergeable)
        result.source = source
        for extra in mergeable[1:]:
            extra_chunk_ids = list(
                (
                    await session.scalars(
                        select(SemanticChunk.id).where(SemanticChunk.segment_id == extra.id)
                    )
                ).all()
            )
            for chunk_id in extra_chunk_ids:
                try:
                    await session.execute(
                        text("DELETE FROM semantic_vectors WHERE chunk_id = :chunk_id"),
                        {"chunk_id": chunk_id},
                    )
                except Exception:
                    pass
            await session.delete(extra)
    else:
        result = HistorySegment(
            account_id=account_id,
            chat_id=chat_id,
            oldest_message_id=oldest.telegram_message_id,
            newest_message_id=newest.telegram_message_id,
            oldest_at=oldest.sent_at,
            newest_at=newest.sent_at,
            reaches_latest=reaches_latest,
            reaches_oldest=reaches_oldest,
            source=source,
        )
        session.add(result)
    await session.flush()
    return result


async def chat_message_page(
    session: AsyncSession, chat_id: int, *, before_message_id: int | None = None, limit: int = 50
) -> tuple[list[MessageView], str | None, Coverage]:
    conditions = [Message.chat_id == chat_id]
    if before_message_id is not None:
        conditions.append(Message.telegram_message_id < before_message_id)
    query = (
        select(Message, Chat.title)
        .join(Chat, Chat.id == Message.chat_id)
        .where(*conditions)
        .order_by(Message.telegram_message_id.desc())
        .limit(limit + 1)
    )
    rows = list((await session.execute(query)).all())
    has_more = len(rows) > limit
    rows = rows[:limit]
    views = [_message_view(message, title) for message, title in rows]
    next_cursor = str(rows[-1][0].telegram_message_id) if has_more and rows else None
    segments = list(
        (
            await session.scalars(
                select(HistorySegment).where(HistorySegment.chat_id == chat_id)
            )
        ).all()
    )
    coverage = Coverage(
        mode="cache",
        complete=any(item.reaches_latest and item.reaches_oldest for item in segments),
        scanned_messages=len(views),
        cached_messages=len(views),
        actual_time_range=_time_range([row[0] for row in rows]),
        remaining_cursor=next_cursor,
        limitations=[] if segments else ["Only locally cached messages are available"],
    )
    if next_cursor is None and rows:
        oldest_loaded = rows[-1][0].telegram_message_id
        covering = next(
            (
                item
                for item in segments
                if item.oldest_message_id <= oldest_loaded <= item.newest_message_id
            ),
            None,
        )
        if covering is not None and not covering.reaches_oldest:
            next_cursor = str(oldest_loaded)
            coverage.remaining_cursor = next_cursor
            coverage.limitations.append("Older messages remain on Telegram")
        elif covering is None:
            # An isolated server-search hit below a verified segment must not move
            # the Telegram history cursor past the intervening gap.
            unresolved_above = [
                item.oldest_message_id
                for item in segments
                if not item.reaches_oldest and item.oldest_message_id > oldest_loaded
            ]
            next_cursor = str(max(unresolved_above, default=oldest_loaded))
            coverage.remaining_cursor = next_cursor
            coverage.limitations.append(
                "Cached results contain a history gap; hydrate from the verified boundary"
            )
    return views, next_cursor, coverage


async def local_search(
    session: AsyncSession,
    query: str,
    filters: SearchFilters,
    *,
    limit: int = 200,
) -> list[tuple[Message, str, float]]:
    query = query.strip()
    if not query:
        return []
    ids_with_score: list[tuple[int, float]] = []
    if len(query) >= 3:
        escaped = query.replace('"', '""')
        try:
            filter_sql: list[str] = ["m.deleted_at IS NULL"]
            parameters: dict[str, Any] = {
                "query": f'"{escaped}"',
                "limit": limit * 2,
            }
            if filters.chat_id is not None:
                filter_sql.append("m.chat_id = :chat_id")
                parameters["chat_id"] = filters.chat_id
            if filters.sender_id is not None:
                filter_sql.append("m.sender_id = :sender_id")
                parameters["sender_id"] = filters.sender_id
            if filters.start is not None:
                filter_sql.append("m.sent_at >= :start")
                parameters["start"] = filters.start
            if filters.end is not None:
                filter_sql.append("m.sent_at <= :end")
                parameters["end"] = filters.end
            if filters.attachment_type is not None:
                category = filters.attachment_type.casefold()
                if category == "image":
                    filter_sql.append("m.media_kind IN ('photo','image','sticker')")
                elif category == "file":
                    filter_sql.append(
                        "m.media_kind IS NOT NULL AND m.media_kind NOT IN ('photo','image','sticker')"
                    )
                elif category == "link":
                    filter_sql.append("(m.text LIKE '%http://%' OR m.text LIKE '%https://%')")
                else:
                    filter_sql.append("m.media_kind = :attachment_type")
                    parameters["attachment_type"] = filters.attachment_type
            rows = await session.execute(
                text(
                    "SELECT CAST(f.message_id AS INTEGER), bm25(messages_fts) "
                    "FROM messages_fts AS f "
                    "JOIN messages AS m ON m.id = CAST(f.message_id AS INTEGER) "
                    "WHERE messages_fts MATCH :query AND "
                    + " AND ".join(filter_sql)
                    + " ORDER BY bm25(messages_fts) LIMIT :limit"
                ),
                parameters,
            )
            ids_with_score = [(int(row[0]), -float(row[1])) for row in rows]
        except Exception:
            ids_with_score = []
    if not ids_with_score:
        like = f"%{query}%"
        fallback_query = (
            select(Message.id)
            .join(Chat, Chat.id == Message.chat_id)
            .where(
                Message.deleted_at.is_(None),
                or_(
                    Message.text.ilike(like),
                    Message.sender_name.ilike(like),
                    Chat.title.ilike(like),
                ),
            )
        )
        if filters.chat_id is not None:
            fallback_query = fallback_query.where(Message.chat_id == filters.chat_id)
        if filters.sender_id is not None:
            fallback_query = fallback_query.where(Message.sender_id == filters.sender_id)
        if filters.start is not None:
            fallback_query = fallback_query.where(Message.sent_at >= filters.start)
        if filters.end is not None:
            fallback_query = fallback_query.where(Message.sent_at <= filters.end)
        if filters.attachment_type is not None:
            fallback_query = fallback_query.where(
                _attachment_condition(filters.attachment_type)
            )
        fallback = await session.execute(
            fallback_query.order_by(Message.sent_at.desc()).limit(limit * 2)
        )
        ids_with_score = [(int(row[0]), 1.0 / (index + 1)) for index, row in enumerate(fallback)]
    if not ids_with_score:
        return []

    scores = dict(ids_with_score)
    conditions = [Message.id.in_(scores), Message.deleted_at.is_(None)]
    if filters.chat_id is not None:
        conditions.append(Message.chat_id == filters.chat_id)
    if filters.sender_id is not None:
        conditions.append(Message.sender_id == filters.sender_id)
    if filters.start is not None:
        conditions.append(Message.sent_at >= filters.start)
    if filters.end is not None:
        conditions.append(Message.sent_at <= filters.end)
    if filters.attachment_type is not None:
        conditions.append(_attachment_condition(filters.attachment_type))
    found = list(
        (
            await session.execute(
                select(Message, Chat.title)
                .join(Chat, Chat.id == Message.chat_id)
                .where(*conditions)
            )
        ).all()
    )
    found.sort(key=lambda row: scores.get(row[0].id, 0), reverse=True)
    return [(message, title, scores[message.id]) for message, title in found[:limit]]


async def persist_search_results(
    session: AsyncSession,
    run_id: str,
    local: list[Message],
    remote: list[Message],
) -> None:
    local_rank = {message.id: index + 1 for index, message in enumerate(local)}
    remote_rank = {message.id: index + 1 for index, message in enumerate(remote)}
    all_ids = set(local_rank) | set(remote_rank)
    existing = {
        item.message_id: item
        for item in (
            await session.scalars(select(SearchResult).where(SearchResult.run_id == run_id))
        ).all()
    }
    for message_id in all_ids:
        item = existing.get(message_id)
        if item is None:
            item = SearchResult(run_id=run_id, message_id=message_id)
            session.add(item)
        item.local_rank = local_rank.get(message_id)
        item.remote_rank = remote_rank.get(message_id)
        item.origin = "both" if message_id in local_rank and message_id in remote_rank else (
            "local" if message_id in local_rank else "telegram"
        )
        item.rrf_score = sum(
            1.0 / (60 + rank)
            for rank in (item.local_rank, item.remote_rank)
            if rank is not None
        )


async def clear_cache(
    session: AsyncSession,
    *,
    chat_id: int | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
) -> tuple[int, list[str], set[int]]:
    conditions = []
    if chat_id is not None:
        conditions.append(Message.chat_id == chat_id)
    if start is not None:
        conditions.append(Message.sent_at >= start)
    if end is not None:
        conditions.append(Message.sent_at <= end)
    query = select(Message).options(selectinload(Message.attachments))
    if conditions:
        query = query.where(*conditions)
    messages = list((await session.scalars(query)).all())
    affected_chat_ids = {message.chat_id for message in messages}
    deleted_by_chat: dict[int, set[int]] = {}
    for message in messages:
        deleted_by_chat.setdefault(message.chat_id, set()).add(message.telegram_message_id)
    paths = [a.local_path for message in messages for a in message.attachments if a.local_path]
    ids = [message.id for message in messages]
    for message in messages:
        await _invalidate_ask_runs(session, message.id)
        await session.execute(delete(TodayItem).where(TodayItem.message_id == message.id))
        await _delete_chunks_for_message(
            session, message.chat_id, message.telegram_message_id
        )
        await session.execute(
            Evidence.__table__.update()
            .where(Evidence.message_id == message.id)
            .values(deleted=True, quote="")
        )
        await session.execute(
            text("DELETE FROM messages_fts WHERE message_id = :message_id"),
            {"message_id": str(message.id)},
        )
    if ids:
        await session.execute(delete(Message).where(Message.id.in_(ids)))
    # Preserve coverage outside the removed time window. Each intersecting segment is
    # recomputed from its remaining cached messages and split at deleted ID runs. This is
    # conservative: neither side claims an upstream boundary after a middle deletion.
    for affected_chat_id in affected_chat_ids:
        segments = list(
            (
                await session.scalars(
                    select(HistorySegment).where(
                        HistorySegment.chat_id == affected_chat_id
                    )
                )
            ).all()
        )
        removed_ids = deleted_by_chat.get(affected_chat_id, set())
        for segment in segments:
            removed_inside = sorted(
                message_id
                for message_id in removed_ids
                if segment.oldest_message_id <= message_id <= segment.newest_message_id
            )
            if not removed_inside:
                continue
            remaining = list(
                (
                    await session.scalars(
                        select(Message)
                        .where(
                            Message.chat_id == affected_chat_id,
                            Message.telegram_message_id >= segment.oldest_message_id,
                            Message.telegram_message_id <= segment.newest_message_id,
                            Message.id.not_in(ids),
                        )
                        .order_by(Message.telegram_message_id)
                    )
                ).all()
            )
            old_oldest = segment.oldest_message_id
            old_newest = segment.newest_message_id
            old_reaches_oldest = segment.reaches_oldest
            old_reaches_latest = segment.reaches_latest
            segment_chunk_ids = list(
                (
                    await session.scalars(
                        select(SemanticChunk.id).where(
                            SemanticChunk.segment_id == segment.id
                        )
                    )
                ).all()
            )
            for chunk_id in segment_chunk_ids:
                try:
                    await session.execute(
                        text("DELETE FROM semantic_vectors WHERE chunk_id = :chunk_id"),
                        {"chunk_id": chunk_id},
                    )
                except Exception:
                    pass
            await session.delete(segment)
            if not remaining:
                continue
            groups: list[list[Message]] = []
            current: list[Message] = []
            for message in remaining:
                if current and any(
                    current[-1].telegram_message_id < deleted_id < message.telegram_message_id
                    for deleted_id in removed_inside
                ):
                    groups.append(current)
                    current = []
                current.append(message)
            if current:
                groups.append(current)
            for group in groups:
                lowest = min(group, key=lambda value: value.telegram_message_id)
                highest = max(group, key=lambda value: value.telegram_message_id)
                session.add(
                    HistorySegment(
                        account_id=segment.account_id,
                        chat_id=affected_chat_id,
                        oldest_message_id=lowest.telegram_message_id,
                        newest_message_id=highest.telegram_message_id,
                        oldest_at=lowest.sent_at,
                        newest_at=highest.sent_at,
                        reaches_oldest=(
                            old_reaches_oldest
                            and lowest.telegram_message_id == old_oldest
                        ),
                        reaches_latest=(
                            old_reaches_latest
                            and highest.telegram_message_id == old_newest
                        ),
                        source=segment.source,
                    )
                )
    return len(ids), paths, affected_chat_ids


def _message_view(
    message: Message,
    chat_title: str,
    *,
    origin: str | None = None,
    score: float | None = None,
) -> MessageView:
    return MessageView(
        id=message.id,
        chat_id=message.chat_id,
        peer_id=message.peer_id,
        telegram_message_id=message.telegram_message_id,
        sender_id=message.sender_id,
        sender_name=message.sender_name,
        text=message.text,
        sent_at=message.sent_at,
        edited_at=message.edited_at,
        outgoing=message.outgoing,
        mentioned=message.mentioned,
        reply_to_message_id=message.reply_to_message_id,
        media_kind=message.media_kind,
        media=message.media or {},
        deleted_at=message.deleted_at,
        source_revision=message.source_revision,
        chat_title=chat_title,
        origin=origin,
        score=score,
    )


def _time_range(messages: Iterable[Message]) -> TimeRange | None:
    dates = [item.sent_at for item in messages]
    return TimeRange(start=min(dates), end=max(dates)) if dates else None


def _message_fingerprint(message: Message) -> str:
    payload = (
        message.text,
        message.edited_at.isoformat() if message.edited_at else None,
        message.media_kind,
        _normalized_media(message.media),
    )
    return hashlib.sha256(json.dumps(payload, default=str, sort_keys=True).encode()).hexdigest()


def _telegram_fingerprint(message: TelegramMessage) -> str:
    payload = (
        message.text,
        message.edited_at.isoformat() if message.edited_at else None,
        message.media_kind,
        _normalized_media(message.media),
    )
    return hashlib.sha256(json.dumps(payload, default=str, sort_keys=True).encode()).hexdigest()


def _normalized_media(media: dict[str, Any] | None) -> dict[str, Any]:
    value = media or {}
    telegram_id = value.get("telegram_file_id", value.get("id"))
    return {
        "telegram_file_id": str(telegram_id) if telegram_id is not None else None,
        "name": value.get("name") or value.get("file_name"),
        "mime_type": value.get("mime_type"),
        "size": value.get("size") or value.get("size_bytes"),
    }


def _attachment_condition(category: str):  # type: ignore[no-untyped-def]
    normalized = category.casefold()
    if normalized == "image":
        return Message.media_kind.in_(["photo", "image", "sticker"])
    if normalized == "file":
        return and_(
            Message.media_kind.is_not(None),
            Message.media_kind.not_in(["photo", "image", "sticker"]),
        )
    if normalized == "link":
        return or_(Message.text.ilike("%http://%"), Message.text.ilike("%https://%"))
    return Message.media_kind == category


new_id = lambda: uuid.uuid4().hex


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
