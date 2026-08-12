"""Reproducible 100k-message local Search/Ask retrieval benchmark.

Run from ``backend`` with::

    uv run python benchmarks/search_benchmark.py

The benchmark intentionally uses a deterministic in-process query embedding so the
measurement contains SQLite/FTS/sqlite-vec work, but no model or network latency.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import statistics
import struct
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import insert, text

from relora.ai import EmbeddingModel
from relora.database import Database
from relora.models import Chat, HistorySegment, Message, SemanticChunk
from relora.repositories import local_search
from relora.schemas import SearchFilters
from relora.semantic import SemanticIndexService


DIMENSIONS = 384


class BenchmarkEmbedding(EmbeddingModel):
    name = "benchmark-local-384"
    dimensions = DIMENSIONS

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [_vector(7) for _ in texts]


def _vector(theme: int) -> list[float]:
    value = [0.0] * DIMENSIONS
    value[theme % 32] = 1.0
    value[32 + (theme * 7) % 64] = 0.35
    norm = math.sqrt(sum(item * item for item in value))
    return [item / norm for item in value]


def _pack(vector: list[float]) -> bytes:
    return struct.pack(f"<{len(vector)}f", *vector)


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * 0.95) - 1)]


async def _seed(database: Database, count: int, chunk_size: int = 5) -> None:
    now = datetime.now(timezone.utc)
    async with database.sessions() as session:
        session.add(
            Chat(
                id=1,
                account_id="benchmark",
                peer_id=1001,
                kind="channel",
                title="中英混合 Benchmark",
                last_message_at=now,
            )
        )
        await session.flush()
        batch_size = 2_000
        for offset in range(0, count, batch_size):
            rows = []
            fts_rows = []
            for index in range(offset + 1, min(count, offset + batch_size) + 1):
                marker = "发布窗口 beacon-rare" if index % 997 == 0 else "日常进展"
                body = f"{marker} · Project update {index} · 中英混合状态与讨论"
                sent_at = now - timedelta(seconds=count - index)
                rows.append(
                    {
                        "id": index,
                        "account_id": "benchmark",
                        "chat_id": 1,
                        "peer_id": 1001,
                        "telegram_message_id": index,
                        "sender_id": index % 73,
                        "sender_name": f"成员 {index % 73}",
                        "text": body,
                        "sent_at": sent_at,
                        "edited_at": None,
                        "reply_to_message_id": None,
                        "grouped_id": None,
                        "outgoing": False,
                        "mentioned": False,
                        "media_kind": None,
                        "media": {},
                        "source_revision": 1,
                        "deleted_at": None,
                        "created_at": now,
                        "updated_at": now,
                    }
                )
                fts_rows.append(
                    {
                        "message_id": str(index),
                        "body": body,
                        "sender_name": f"成员 {index % 73}",
                        "chat_title": "中英混合 Benchmark",
                    }
                )
            await session.execute(insert(Message), rows)
            await session.execute(
                text(
                    "INSERT INTO messages_fts(message_id, body, sender_name, chat_title) "
                    "VALUES (:message_id, :body, :sender_name, :chat_title)"
                ),
                fts_rows,
            )
            await session.commit()

        segment = HistorySegment(
            id=1,
            account_id="benchmark",
            chat_id=1,
            oldest_message_id=1,
            newest_message_id=count,
            oldest_at=now - timedelta(seconds=count - 1),
            newest_at=now,
            reaches_oldest=True,
            reaches_latest=True,
            source="history_page",
        )
        session.add(segment)
        await session.commit()

        chunk_rows = []
        vector_rows = []
        chunk_id = 0
        for first in range(1, count + 1, chunk_size):
            chunk_id += 1
            message_ids = list(range(first, min(first + chunk_size, count + 1)))
            theme = chunk_id % 32
            vector = _vector(theme)
            packed = _pack(vector)
            chunk_rows.append(
                {
                    "id": chunk_id,
                    "chat_id": 1,
                    "segment_id": 1,
                    "first_message_id": first,
                    "last_message_id": message_ids[-1],
                    "text": f"主题 {theme} Project semantic chunk {chunk_id}",
                    "message_ids": message_ids,
                    "embedding": packed,
                    "embedding_model": BenchmarkEmbedding.name,
                    "source_revision": 1,
                    "created_at": now,
                    "updated_at": now,
                }
            )
            vector_rows.append({"chunk_id": chunk_id, "embedding": packed})
            if len(chunk_rows) >= 1_000:
                await session.execute(insert(SemanticChunk), chunk_rows)
                await session.execute(
                    text(
                        "INSERT OR REPLACE INTO semantic_vectors(chunk_id, embedding) "
                        "VALUES (:chunk_id, :embedding)"
                    ),
                    vector_rows,
                )
                await session.commit()
                chunk_rows, vector_rows = [], []
        if chunk_rows:
            await session.execute(insert(SemanticChunk), chunk_rows)
            await session.execute(
                text(
                    "INSERT OR REPLACE INTO semantic_vectors(chunk_id, embedding) "
                    "VALUES (:chunk_id, :embedding)"
                ),
                vector_rows,
            )
            await session.commit()


async def run(count: int, samples: int) -> int:
    with tempfile.TemporaryDirectory(prefix="relora-benchmark-") as directory:
        database = Database(f"sqlite+aiosqlite:///{Path(directory) / 'benchmark.sqlite3'}")
        await database.initialize()
        if database.fts_tokenizer != "trigram":
            raise RuntimeError("SQLite trigram tokenizer is required for this benchmark")
        if not database.vector_available:
            raise RuntimeError("sqlite-vec 0.1.9 is required for the hybrid benchmark")
        started = time.perf_counter()
        await _seed(database, count)
        seed_seconds = time.perf_counter() - started

        semantic = SemanticIndexService(
            database,
            BenchmarkEmbedding(),
            user_enabled=True,
        )
        keyword_ms: list[float] = []
        hybrid_ms: list[float] = []
        async with database.sessions() as session:
            # Warm SQLite pages and prepared statements before collecting samples.
            await local_search(session, "发布窗口", SearchFilters(), limit=50)
            await semantic.hybrid_message_ids(
                session, "主题 7 的进展", SearchFilters(), limit=50
            )
            for _ in range(samples):
                started = time.perf_counter()
                keyword = await local_search(
                    session, "发布窗口", SearchFilters(), limit=50
                )
                keyword_ms.append((time.perf_counter() - started) * 1_000)
                if not keyword:
                    raise RuntimeError("benchmark keyword query returned no results")

                started = time.perf_counter()
                hybrid, _limitations = await semantic.hybrid_message_ids(
                    session, "主题 7 的进展", SearchFilters(), limit=50
                )
                hybrid_ms.append((time.perf_counter() - started) * 1_000)
                if not hybrid:
                    raise RuntimeError("benchmark hybrid query returned no results")

        await database.engine.dispose()
        keyword_p95 = _p95(keyword_ms)
        hybrid_p95 = _p95(hybrid_ms)
        print(f"messages={count:,} samples={samples} seed={seed_seconds:.1f}s")
        print(
            f"keyword p50={statistics.median(keyword_ms):.1f}ms "
            f"p95={keyword_p95:.1f}ms target<250ms"
        )
        print(
            f"hybrid  p50={statistics.median(hybrid_ms):.1f}ms "
            f"p95={hybrid_p95:.1f}ms target<500ms"
        )
        passed = keyword_p95 < 250 and hybrid_p95 < 500
        print("PASS" if passed else "FAIL")
        return 0 if passed else 1


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--messages", type=int, default=100_000)
    parser.add_argument("--samples", type=int, default=25)
    args = parser.parse_args()
    raise SystemExit(asyncio.run(run(args.messages, args.samples)))


if __name__ == "__main__":
    main()
