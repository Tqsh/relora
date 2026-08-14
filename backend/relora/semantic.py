from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .ai import EmbeddingModel, VectorIndex
from .database import Database
from .models import HistorySegment, Message, SemanticChunk
from .repositories import _attachment_condition, local_search
from .schemas import MessageQueryFilters


@dataclass(slots=True)
class ChunkSpec:
    first_message_id: int
    last_message_id: int
    text: str
    message_ids: list[int]
    source_revision: int

    @property
    def identity(self) -> tuple[int, int, str, tuple[int, ...], int]:
        return (
            self.first_message_id,
            self.last_message_id,
            self.text,
            tuple(self.message_ids),
            self.source_revision,
        )


class SemanticIndexService:
    """Builds and queries semantic chunks without ever crossing a verified history segment."""

    def __init__(
        self,
        database: Database,
        embedding_model: EmbeddingModel | None = None,
        vector_index: VectorIndex | None = None,
        *,
        user_enabled: bool | None = None,
    ) -> None:
        self.database = database
        self.embedding_model = embedding_model
        self.vector_index = vector_index or VectorIndex()
        self.user_enabled = embedding_model is not None if user_enabled is None else user_enabled
        self.last_error: str | None = None

    @property
    def enabled(self) -> bool:
        return self.embedding_model is not None and self.user_enabled

    @property
    def configured(self) -> bool:
        return self.embedding_model is not None

    def set_enabled(self, enabled: bool) -> None:
        self.user_enabled = bool(enabled)

    @property
    def available(self) -> bool:
        return self.enabled and self.last_error is None

    @property
    def model_name(self) -> str | None:
        return self.embedding_model.name if self.embedding_model else None

    async def rebuild_all(self) -> None:
        async with self.database.sessions() as session:
            segment_ids = list((await session.scalars(select(HistorySegment.id))).all())
        for segment_id in segment_ids:
            await self.rebuild_segment_by_id(segment_id)

    async def rebuild_chat(self, chat_id: int) -> None:
        async with self.database.sessions() as session:
            segment_ids = list(
                (
                    await session.scalars(
                        select(HistorySegment.id).where(HistorySegment.chat_id == chat_id)
                    )
                ).all()
            )
        for segment_id in segment_ids:
            await self.rebuild_segment_by_id(segment_id)

    async def rebuild_containing_message(self, chat_id: int, telegram_message_id: int) -> None:
        async with self.database.sessions() as session:
            segment_ids = list(
                (
                    await session.scalars(
                        select(HistorySegment.id).where(
                            HistorySegment.chat_id == chat_id,
                            HistorySegment.oldest_message_id <= telegram_message_id,
                            HistorySegment.newest_message_id >= telegram_message_id,
                        )
                    )
                ).all()
            )
        for segment_id in segment_ids:
            await self.rebuild_segment_by_id(segment_id)

    async def rebuild_segment_by_id(self, segment_id: int) -> None:
        async with self.database.sessions() as session:
            segment = await session.get(HistorySegment, segment_id)
            if segment is None:
                return
            await self.rebuild_segment(session, segment)
            await session.commit()

    async def rebuild_segment(
        self, session: AsyncSession, segment: HistorySegment
    ) -> list[SemanticChunk]:
        messages = list(
            (
                await session.scalars(
                    select(Message)
                    .where(
                        Message.chat_id == segment.chat_id,
                        Message.telegram_message_id >= segment.oldest_message_id,
                        Message.telegram_message_id <= segment.newest_message_id,
                        Message.deleted_at.is_(None),
                        Message.text.is_not(None),
                    )
                    .order_by(Message.sent_at, Message.telegram_message_id)
                )
            ).all()
        )
        specs = build_chunk_specs(messages)
        existing = list(
            (
                await session.scalars(
                    select(SemanticChunk).where(SemanticChunk.segment_id == segment.id)
                )
            ).all()
        )
        by_identity: dict[tuple[int, int, str, tuple[int, ...], int], SemanticChunk] = {
            (
                item.first_message_id,
                item.last_message_id,
                item.text,
                tuple(int(value) for value in (item.message_ids or [])),
                item.source_revision,
            ): item
            for item in existing
        }
        desired: list[SemanticChunk] = []
        retained_ids: set[int] = set()
        for spec in specs:
            chunk = by_identity.get(spec.identity)
            if chunk is None:
                chunk = SemanticChunk(
                    chat_id=segment.chat_id,
                    segment_id=segment.id,
                    first_message_id=spec.first_message_id,
                    last_message_id=spec.last_message_id,
                    text=spec.text,
                    message_ids=spec.message_ids,
                    source_revision=spec.source_revision,
                )
                session.add(chunk)
                await session.flush()
            desired.append(chunk)
            retained_ids.add(chunk.id)

        for chunk in existing:
            if chunk.id not in retained_ids:
                await self.vector_index.delete(session, chunk.id)

        if not self.enabled or not self.embedding_model or not desired:
            return desired

        pending = [
            chunk
            for chunk in desired
            if chunk.embedding is None or chunk.embedding_model != self.embedding_model.name
        ]
        if not pending:
            self.last_error = None
            return desired
        try:
            vectors = await self.embedding_model.embed([chunk.text for chunk in pending])
            if len(vectors) != len(pending):
                raise ValueError("embedding provider returned the wrong vector count")
            for chunk, vector in zip(pending, vectors, strict=True):
                if len(vector) != self.embedding_model.dimensions:
                    raise ValueError(
                        f"embedding dimension mismatch: expected {self.embedding_model.dimensions}, got {len(vector)}"
                    )
                chunk.embedding_model = self.embedding_model.name
                await self.vector_index.upsert(session, chunk, vector)
            self.last_error = None
        except Exception as exc:
            # Chunks remain usable for FTS/message retrieval. A future rebuild retries them.
            self.last_error = f"{type(exc).__name__}: {exc}"[:500]
            for chunk in pending:
                await self.vector_index.clear_embedding(session, chunk)
        return desired

    async def hybrid_message_ids(
        self,
        session: AsyncSession,
        query: str,
        filters: MessageQueryFilters,
        *,
        limit: int = 200,
        candidate_message_ids: set[int] | None = None,
    ) -> tuple[list[int], list[str]]:
        keyword_rows = await local_search(session, query, filters, limit=max(limit, 50))
        keyword_ids = [message.id for message, _, _ in keyword_rows]
        if candidate_message_ids is not None:
            keyword_ids = [value for value in keyword_ids if value in candidate_message_ids]
        ranks: dict[int, float] = {
            message_id: 1.0 / (60 + rank)
            for rank, message_id in enumerate(keyword_ids, start=1)
        }
        limitations: list[str] = []
        if not self.enabled or not self.embedding_model:
            limitations.append("Semantic embedding is disabled; Ask used keyword retrieval")
            return _ranked_ids(ranks, candidate_message_ids, limit), limitations
        explicit_candidates = candidate_message_ids
        try:
            query_vectors = await self.embedding_model.embed([query])
            if len(query_vectors) != 1:
                raise ValueError("embedding provider returned the wrong query vector count")
            vector = query_vectors[0]
            if len(vector) != self.embedding_model.dimensions:
                raise ValueError("embedding query dimension mismatch")
            # Always let sqlite-vec perform the first-stage KNN when available. Passing
            # every chunk ID would force the portable Python cosine path and load the
            # entire 100k-message index. Scoped searches over-fetch a bounded KNN set,
            # then apply message filters to that small candidate pool.
            vector_results = await self.vector_index.search(
                session,
                vector,
                limit=max(50, min(2000, limit * 8)),
                candidate_ids=None,
            )
            vector_chunk_ids = [chunk_id for chunk_id, _score in vector_results]
            chunks = list(
                (
                    await session.scalars(
                        select(SemanticChunk).where(SemanticChunk.id.in_(vector_chunk_ids))
                    )
                ).all()
            ) if vector_chunk_ids else []
            chunk_by_id = {chunk.id: chunk for chunk in chunks}
            pooled_message_ids = {
                int(raw_id) for chunk in chunks for raw_id in (chunk.message_ids or [])
            }
            scope_ids: set[int] | None = explicit_candidates
            has_filters = any(
                value is not None
                for value in (
                    filters.chat_id,
                    filters.sender_id,
                    filters.start,
                    filters.end,
                    filters.attachment_type,
                )
            )
            if pooled_message_ids and has_filters:
                message_conditions = [
                    Message.id.in_(pooled_message_ids), Message.deleted_at.is_(None)
                ]
                if filters.chat_id is not None:
                    message_conditions.append(Message.chat_id == filters.chat_id)
                if filters.sender_id is not None:
                    message_conditions.append(Message.sender_id == filters.sender_id)
                if filters.start is not None:
                    message_conditions.append(Message.sent_at >= filters.start)
                if filters.end is not None:
                    message_conditions.append(Message.sent_at <= filters.end)
                if filters.attachment_type is not None:
                    message_conditions.append(_attachment_condition(filters.attachment_type))
                filtered = set(
                    (await session.scalars(select(Message.id).where(*message_conditions))).all()
                )
                scope_ids = filtered if scope_ids is None else scope_ids & filtered
            if not chunks:
                limitations.append("No semantic chunks cover this scope; Ask used keyword retrieval")
            vector_rank = 0
            seen_vector_messages: set[int] = set()
            for chunk_id, _score in vector_results:
                chunk = chunk_by_id.get(chunk_id)
                if not chunk:
                    continue
                for raw_message_id in chunk.message_ids or []:
                    message_id = int(raw_message_id)
                    if scope_ids is not None and message_id not in scope_ids:
                        continue
                    if message_id in seen_vector_messages:
                        continue
                    seen_vector_messages.add(message_id)
                    vector_rank += 1
                    ranks[message_id] = ranks.get(message_id, 0.0) + 1.0 / (
                        60 + vector_rank
                    )
            self.last_error = None
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"[:500]
            limitations.append("Semantic retrieval failed; Ask used keyword retrieval")
        return _ranked_ids(ranks, explicit_candidates, limit), limitations


def build_chunk_specs(messages: list[Message]) -> list[ChunkSpec]:
    """Chunk one verified segment: max 6 messages, ~120 tokens, 10-minute adjacency."""
    pieces: list[tuple[Message, str]] = []
    for message in messages:
        text_value = (message.text or "").strip()
        if not text_value:
            continue
        for fragment in _split_text(text_value, max_tokens=120, overlap_tokens=20):
            pieces.append((message, fragment))

    specs: list[ChunkSpec] = []
    current: list[tuple[Message, str]] = []
    current_tokens = 0
    unique_messages: set[int] = set()
    previous_at: datetime | None = None
    for message, fragment in pieces:
        sent_at = _aware(message.sent_at)
        fragment_tokens = _token_estimate(fragment)
        new_message = message.id not in unique_messages
        time_break = previous_at is not None and sent_at - previous_at > timedelta(minutes=10)
        capacity_break = (
            current
            and (
                (new_message and len(unique_messages) >= 6)
                or current_tokens + fragment_tokens > 120
            )
        )
        if current and (time_break or capacity_break):
            specs.append(_chunk_spec(current))
            current, current_tokens, unique_messages = [], 0, set()
        current.append((message, fragment))
        current_tokens += fragment_tokens
        unique_messages.add(message.id)
        previous_at = sent_at
    if current:
        specs.append(_chunk_spec(current))
    return specs


def _chunk_spec(items: list[tuple[Message, str]]) -> ChunkSpec:
    ordered_ids = list(dict.fromkeys(message.id for message, _ in items))
    telegram_ids = [message.telegram_message_id for message, _ in items]
    revisions = [message.source_revision for message, _ in items]
    text_value = "\n".join(
        f"{message.sender_name + ': ' if message.sender_name else ''}{fragment}"
        for message, fragment in items
    )
    return ChunkSpec(
        first_message_id=min(telegram_ids),
        last_message_id=max(telegram_ids),
        text=text_value,
        message_ids=ordered_ids,
        source_revision=max(revisions, default=1),
    )


def _split_text(value: str, *, max_tokens: int, overlap_tokens: int) -> list[str]:
    encoded = value.encode("utf-8")
    max_bytes = max_tokens * 4
    overlap_bytes = overlap_tokens * 4
    if len(encoded) <= max_bytes:
        return [value]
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
        if end <= offset:
            break
        fragments.append(fragment)
        if end == len(encoded):
            break
        next_offset = max(offset + 1, end - overlap_bytes)
        while next_offset < end:
            try:
                encoded[next_offset:end].decode("utf-8")
                break
            except UnicodeDecodeError:
                next_offset += 1
        offset = next_offset
    return fragments


def _token_estimate(value: str) -> int:
    return max(1, (len(value.encode("utf-8")) + 3) // 4)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _ranked_ids(
    ranks: dict[int, float], candidates: set[int] | None, limit: int
) -> list[int]:
    ranked = [value for value, _ in sorted(ranks.items(), key=lambda item: item[1], reverse=True)]
    if candidates is not None:
        ranked.extend(value for value in sorted(candidates) if value not in ranks)
    return ranked[:limit]
