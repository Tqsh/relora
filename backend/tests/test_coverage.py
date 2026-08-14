from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import sqlite3

from sqlalchemy import func, select, text

from relora.ai import VectorIndex
from relora.database import Database
from relora.models import AskBatch, AskRun, Evidence, HistorySegment, Message, SemanticChunk
from relora.repositories import add_history_segment, clear_cache, local_search, upsert_message
from relora.schemas import MessageQueryFilters
from relora.services import _range_covered
from relora.telegram import TelegramMessage


async def test_segments_merge_only_with_overlap_or_explicit_bridge(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{(tmp_path / 'coverage.db').as_posix()}")
    await database.initialize()
    now = datetime.now(timezone.utc)
    async with database.sessions() as session:
        one = await upsert_message(
            session, TelegramMessage(peer_id=1, message_id=100, sent_at=now), "history_page"
        )
        two = await upsert_message(
            session, TelegramMessage(peer_id=1, message_id=98, sent_at=now), "history_page"
        )
        await add_history_segment(session, one.chat_id, [one], source="history_page")
        await add_history_segment(session, one.chat_id, [two], source="history_page")
        await session.commit()
        assert len((await session.scalars(__import__('sqlalchemy').select(HistorySegment))).all()) == 2

        three = await upsert_message(
            session, TelegramMessage(peer_id=1, message_id=95, sent_at=now), "history_page"
        )
        await add_history_segment(
            session,
            one.chat_id,
            [three],
            source="history_page",
            bridge_message_id=98,
        )
        await session.commit()
        assert len((await session.scalars(__import__('sqlalchemy').select(HistorySegment))).all()) == 2
        await session.rollback()
    await database.close()


async def test_server_search_cannot_create_segment(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{(tmp_path / 'coverage.db').as_posix()}")
    await database.initialize()
    now = datetime.now(timezone.utc)
    async with database.sessions() as session:
        message = await upsert_message(
            session, TelegramMessage(peer_id=1, message_id=100, sent_at=now), "server_search"
        )
        try:
            await add_history_segment(session, message.chat_id, [message], source="server_search")
        except ValueError:
            pass
        else:
            raise AssertionError("isolated search hit must not extend history coverage")
        await session.rollback()
    await database.close()


async def test_one_sided_range_requires_the_opposite_telegram_edge(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{(tmp_path / 'range.db').as_posix()}")
    await database.initialize()
    now = datetime.now(timezone.utc)
    async with database.sessions() as session:
        messages = [
            await upsert_message(
                session,
                TelegramMessage(
                    peer_id=1,
                    message_id=index,
                    sent_at=now + timedelta(minutes=index),
                    text=str(index),
                ),
                "history_page",
            )
            for index in (10, 11)
        ]
        await add_history_segment(session, messages[0].chat_id, messages)
        await session.commit()
        assert not await _range_covered(
            session, messages[0].chat_id, messages[0].sent_at, None
        )
        assert not await _range_covered(
            session, messages[0].chat_id, None, messages[-1].sent_at
        )
    await database.close()


async def test_time_range_clear_splits_coverage_and_invalidates_ask(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{(tmp_path / 'clear.db').as_posix()}")
    await database.initialize()
    now = datetime.now(timezone.utc)
    async with database.sessions() as session:
        messages = [
            await upsert_message(
                session,
                TelegramMessage(
                    peer_id=1,
                    message_id=index,
                    sent_at=now + timedelta(minutes=index),
                    text=f"message {index}",
                ),
                "history_page",
            )
            for index in range(1, 7)
        ]
        segment = await add_history_segment(
            session,
            messages[0].chat_id,
            messages,
            reaches_oldest=True,
            reaches_latest=True,
        )
        run = AskRun(
            id="clear-run",
            question="message",
            chat_id=messages[0].chat_id,
            status="complete",
            answer={"answer": "stale body"},
            coverage={"mode": "chat_range", "complete": True},
        )
        session.add(run)
        await session.flush()
        session.add(
            AskBatch(
                run_id=run.id,
                batch_index=0,
                status="complete",
                message_ids=[messages[2].id],
                findings=[{"text": "stale body", "evidence_ids": [f"message:{messages[2].id}"]}],
            )
        )
        session.add(
            Evidence(
                run_id=run.id,
                message_id=messages[2].id,
                telegram_revision=1,
                quote="stale body",
            )
        )
        chunk = SemanticChunk(
            chat_id=messages[0].chat_id,
            segment_id=segment.id,
            first_message_id=1,
            last_message_id=6,
            text="stale body",
            message_ids=[message.id for message in messages],
        )
        session.add(chunk)
        await session.flush()
        await VectorIndex().upsert(session, chunk, [0.01] * 384)
        await session.commit()

        removed, _paths, affected = await clear_cache(
            session,
            start=messages[2].sent_at,
            end=messages[3].sent_at,
        )
        await session.commit()
        assert removed == 2 and affected == {messages[0].chat_id}
        remaining = list(
            (
                await session.scalars(
                    select(Message).order_by(Message.telegram_message_id)
                )
            ).all()
        )
        assert [message.telegram_message_id for message in remaining] == [1, 2, 5, 6]
        segments = list(
            (
                await session.scalars(
                    select(HistorySegment).order_by(HistorySegment.oldest_message_id)
                )
            ).all()
        )
        assert [(item.oldest_message_id, item.newest_message_id) for item in segments] == [
            (1, 2),
            (5, 6),
        ]
        assert segments[0].reaches_oldest and not segments[0].reaches_latest
        assert segments[1].reaches_latest and not segments[1].reaches_oldest
        refreshed_run = await session.get(AskRun, run.id)
        batch = await session.scalar(select(AskBatch).where(AskBatch.run_id == run.id))
        assert refreshed_run.status == "stale" and refreshed_run.answer == {}
        assert batch.status == "stale" and batch.findings == []
        orphan_vectors = await session.scalar(
            text(
                "SELECT count(*) FROM semantic_vectors v "
                "LEFT JOIN semantic_chunks c ON c.id = v.chunk_id WHERE c.id IS NULL"
            )
        )
        assert orphan_vectors == 0
    await database.close()


async def test_media_cache_metadata_does_not_create_false_edits(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{(tmp_path / 'media.db').as_posix()}")
    await database.initialize()
    item = TelegramMessage(
        peer_id=1,
        message_id=1,
        sent_at=datetime.now(timezone.utc),
        text="caption",
        media_kind="document",
        media={"id": "telegram-file", "name": "a.txt", "mime_type": "text/plain", "size": 3},
    )
    async with database.sessions() as session:
        first = await upsert_message(session, item, "history_page")
        await session.commit()
        first_id = first.id
    async with database.sessions() as session:
        repeated = await upsert_message(session, item, "history_page")
        await session.commit()
        assert repeated.id == first_id and repeated.source_revision == 1
    async with database.sessions() as session:
        caption_edit = await upsert_message(
            session, replace(item, text="new caption"), "live_update"
        )
        await session.commit()
        assert caption_edit.source_revision == 2
    async with database.sessions() as session:
        media_edit = await upsert_message(
            session,
            replace(
                item,
                text="new caption",
                media={**item.media, "id": "different-file"},
            ),
            "live_update",
        )
        await session.commit()
        assert media_edit.source_revision == 3
    await database.close()


async def test_local_search_filters_before_limit_and_maps_attachment_categories(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{(tmp_path / 'search.db').as_posix()}")
    await database.initialize()
    now = datetime.now(timezone.utc)
    async with database.sessions() as session:
        for index in range(12):
            await upsert_message(
                session,
                TelegramMessage(
                    peer_id=1,
                    message_id=index + 1,
                    sent_at=now + timedelta(seconds=index),
                    text="commonkeyword other chat",
                ),
                "history_page",
            )
        target = await upsert_message(
            session,
            TelegramMessage(
                peer_id=2,
                message_id=1,
                sent_at=now,
                text="commonkeyword 发布 target",
                media_kind="photo",
                media={"id": "photo"},
            ),
            "history_page",
        )
        document = await upsert_message(
            session,
            TelegramMessage(
                peer_id=2,
                message_id=2,
                sent_at=now,
                text="commonkeyword 发布 document",
                media_kind="document",
                media={"id": "doc"},
            ),
            "history_page",
        )
        link = await upsert_message(
            session,
            TelegramMessage(
                peer_id=2,
                message_id=3,
                sent_at=now,
                text="commonkeyword 发布 https://example.test",
            ),
            "history_page",
        )
        await session.commit()
        long_results = await local_search(
            session, "commonkeyword", MessageQueryFilters(chat_id=target.chat_id), limit=1
        )
        assert long_results and long_results[0][0].chat_id == target.chat_id
        short_results = await local_search(
            session, "发布", MessageQueryFilters(chat_id=target.chat_id), limit=10
        )
        assert {row[0].id for row in short_results} >= {target.id, document.id, link.id}
        images = await local_search(
            session,
            "commonkeyword",
            MessageQueryFilters(chat_id=target.chat_id, attachment_type="image"),
            limit=10,
        )
        files = await local_search(
            session,
            "commonkeyword",
            MessageQueryFilters(chat_id=target.chat_id, attachment_type="file"),
            limit=10,
        )
        links = await local_search(
            session,
            "commonkeyword",
            MessageQueryFilters(chat_id=target.chat_id, attachment_type="link"),
            limit=10,
        )
        assert {row[0].id for row in images} == {target.id}
        assert {row[0].id for row in files} == {document.id}
        assert {row[0].id for row in links} == {link.id}
    await database.close()


async def test_sqlite_vec_database_error_degrades_without_failing_startup(tmp_path, monkeypatch):
    import sqlite_vec

    def broken_load(_connection):  # type: ignore[no-untyped-def]
        raise sqlite3.DatabaseError("extension unavailable")

    monkeypatch.setattr(sqlite_vec, "load", broken_load)
    database = Database(f"sqlite+aiosqlite:///{(tmp_path / 'degraded.db').as_posix()}")
    await database.initialize()
    assert database.vector_available is False
    assert any("sqlite-vec" in reason for reason in database.degraded_reasons)
    await database.close()
