from __future__ import annotations

from datetime import datetime, timedelta, timezone
import asyncio
import time

from asgi_lifespan import LifespanManager
from sqlalchemy import func, select

from relora.ai import VectorIndex
from relora.app import create_app
from relora.config import Settings
from relora.database import Database
from relora.models import AppSetting, HistorySegment, Message, SemanticChunk
from relora.repositories import add_history_segment, upsert_message
from relora.schemas import MessageQueryFilters
from relora.semantic import SemanticIndexService
from relora.telegram import OfflineTelegramGateway, TelegramMessage


class RecordingEmbedding:
    name = "test-384"
    dimensions = 384

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[list[str]] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if self.fail:
            raise RuntimeError("embedding unavailable")
        return [self._vector(text) for text in texts]

    def _vector(self, text: str) -> list[float]:
        vector = [0.0] * self.dimensions
        lowered = text.casefold()
        vector[0] = 1.0 if "semantic-needle" in lowered else 0.01
        vector[1] = 1.0 if "keyword" in lowered else 0.01
        vector[2] = max(0.01, min(1.0, len(text) / 1000))
        return vector


class RecordingVectorIndex(VectorIndex):
    def __init__(self) -> None:
        self.search_candidate_ids: list[set[int] | None] = []

    async def search(self, session, vector, *, limit=50, candidate_ids=None):  # type: ignore[no-untyped-def]
        self.search_candidate_ids.append(candidate_ids)
        return await super().search(
            session, vector, limit=limit, candidate_ids=candidate_ids
        )


class SlowEmbedding(RecordingEmbedding):
    async def embed(self, texts: list[str]) -> list[list[float]]:
        await asyncio.sleep(2)
        return await super().embed(texts)


async def _db(tmp_path) -> Database:
    database = Database(f"sqlite+aiosqlite:///{(tmp_path / 'semantic.db').as_posix()}")
    await database.initialize()
    return database


async def test_chunks_never_cross_history_segments_and_rebuild_is_idempotent(tmp_path):
    database = await _db(tmp_path)
    embedding = RecordingEmbedding()
    semantic = SemanticIndexService(database, embedding)
    now = datetime.now(timezone.utc)
    async with database.sessions() as session:
        first = [
            await upsert_message(
                session,
                TelegramMessage(peer_id=1, message_id=value, sent_at=now, text=f"first {value}"),
                "history_page",
            )
            for value in (100, 99)
        ]
        second = [
            await upsert_message(
                session,
                TelegramMessage(
                    peer_id=1,
                    message_id=value,
                    sent_at=now + timedelta(hours=1),
                    text=f"second {value}",
                ),
                "history_page",
            )
            for value in (80, 79)
        ]
        segment_one = await add_history_segment(session, first[0].chat_id, first)
        segment_two = await add_history_segment(session, second[0].chat_id, second)
        await session.commit()
    await semantic.rebuild_segment_by_id(segment_one.id)
    await semantic.rebuild_segment_by_id(segment_two.id)
    async with database.sessions() as session:
        chunks = list((await session.scalars(select(SemanticChunk))).all())
        assert {chunk.segment_id for chunk in chunks} == {segment_one.id, segment_two.id}
        assert all(
            set(chunk.message_ids).issubset({item.id for item in first})
            or set(chunk.message_ids).issubset({item.id for item in second})
            for chunk in chunks
        )
        count = len(chunks)
    calls = len(embedding.calls)
    await semantic.rebuild_segment_by_id(segment_one.id)
    async with database.sessions() as session:
        assert await session.scalar(select(func.count(SemanticChunk.id))) == count
    assert len(embedding.calls) == calls
    await database.close()


async def test_embedding_is_written_and_hybrid_vector_hit_maps_to_message(tmp_path):
    database = await _db(tmp_path)
    embedding = RecordingEmbedding()
    vector_index = RecordingVectorIndex()
    semantic = SemanticIndexService(database, embedding, vector_index)
    now = datetime.now(timezone.utc)
    async with database.sessions() as session:
        messages = [
            await upsert_message(
                session,
                TelegramMessage(
                    peer_id=1,
                    message_id=index,
                    sent_at=now + timedelta(seconds=index),
                    text=text,
                ),
                "history_page",
            )
            for index, text in ((1, "ordinary cached text"), (2, "semantic-needle payload"))
        ]
        segment = await add_history_segment(session, messages[0].chat_id, messages)
        await session.commit()
    await semantic.rebuild_segment_by_id(segment.id)
    assert embedding.calls
    async with database.sessions() as session:
        chunks = list((await session.scalars(select(SemanticChunk))).all())
        assert chunks and all(chunk.embedding for chunk in chunks)
        ranked, limitations = await semantic.hybrid_message_ids(
            session,
            "semantic-needle",
            MessageQueryFilters(chat_id=messages[0].chat_id),
            limit=10,
        )
        assert messages[1].id in ranked
        assert not any("failed" in value.lower() for value in limitations)
        assert vector_index.search_candidate_ids[-1] is None
    await database.close()


async def test_existing_semantic_rebuild_never_blocks_application_startup(tmp_path):
    url = f"sqlite+aiosqlite:///{(tmp_path / 'startup.db').as_posix()}"
    database = Database(url)
    await database.initialize()
    now = datetime.now(timezone.utc)
    async with database.sessions() as session:
        session.add(AppSetting(key="ui", value={"ai_enabled": True}))
        message = await upsert_message(
            session,
            TelegramMessage(peer_id=1, message_id=1, sent_at=now, text="existing cache"),
            "history_page",
        )
        await add_history_segment(session, message.chat_id, [message])
        await session.commit()
    await database.close()

    settings = Settings(database_url=url, data_dir=tmp_path)
    application = create_app(
        settings,
        gateway=OfflineTelegramGateway(),
        embedding_model=SlowEmbedding(),
    )
    started = time.perf_counter()
    async with LifespanManager(application):
        assert time.perf_counter() - started < 0.75


async def test_disabled_and_failed_embedding_degrade_to_keyword_search(tmp_path):
    database = await _db(tmp_path)
    now = datetime.now(timezone.utc)
    async with database.sessions() as session:
        message = await upsert_message(
            session,
            TelegramMessage(peer_id=1, message_id=1, sent_at=now, text="keyword fallback"),
            "history_page",
        )
        segment = await add_history_segment(session, message.chat_id, [message])
        await session.commit()

    disabled = SemanticIndexService(database)
    await disabled.rebuild_segment_by_id(segment.id)
    async with database.sessions() as session:
        ranked, limitations = await disabled.hybrid_message_ids(
            session, "keyword", MessageQueryFilters(chat_id=message.chat_id), limit=10
        )
        assert message.id in ranked
        assert any("disabled" in value.lower() for value in limitations)

    failing_model = RecordingEmbedding(fail=True)
    failing = SemanticIndexService(database, failing_model)
    await failing.rebuild_segment_by_id(segment.id)
    async with database.sessions() as session:
        ranked, limitations = await failing.hybrid_message_ids(
            session, "keyword", MessageQueryFilters(chat_id=message.chat_id), limit=10
        )
        assert message.id in ranked
        assert any("failed" in value.lower() for value in limitations)
        chunk = await session.scalar(select(SemanticChunk))
        assert chunk and chunk.embedding is None
    assert failing.last_error is not None
    await database.close()
