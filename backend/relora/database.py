from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from .models import Base


FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    message_id UNINDEXED,
    body,
    sender_name,
    chat_title,
    tokenize='trigram'
)
"""


class Database:
    def __init__(self, url: str, *, echo: bool = False) -> None:
        self.vector_available = False
        self._vector_load_error: str | None = None
        self.fts_tokenizer = "unknown"
        self.degraded_reasons: list[str] = []
        connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
        self.engine: AsyncEngine = create_async_engine(
            url,
            echo=echo,
            hide_parameters=True,
            connect_args=connect_args,
        )
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

        if url.startswith("sqlite"):
            @event.listens_for(self.engine.sync_engine, "connect")
            def _sqlite_pragmas(dbapi_connection, _record) -> None:  # type: ignore[no-untyped-def]
                cursor = dbapi_connection.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA busy_timeout=30000")
                cursor.close()
                # sqlite-vec is optional at runtime; FTS-only operation remains supported.
                try:
                    import sqlite_vec

                    adapted = getattr(dbapi_connection, "driver_connection", dbapi_connection)
                    raw = getattr(adapted, "_conn", adapted)
                    raw.enable_load_extension(True)
                    sqlite_vec.load(raw)
                    raw.enable_load_extension(False)
                    self.vector_available = True
                except Exception as exc:
                    self.vector_available = False
                    self._vector_load_error = type(exc).__name__

    async def initialize(self) -> None:
        self.degraded_reasons.clear()
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            try:
                await connection.execute(text(FTS_SCHEMA))
                self.fts_tokenizer = "trigram"
            except Exception:
                # Some minimal SQLite builds omit trigram; plain unicode61 keeps the app usable.
                await connection.execute(
                    text(
                        "CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts "
                        "USING fts5(message_id UNINDEXED, body, sender_name, chat_title)"
                    )
                )
                self.fts_tokenizer = "unicode61"
                self.degraded_reasons.append(
                    "SQLite trigram tokenizer unavailable; short-query fallback is active"
                )
            try:
                await connection.execute(
                    text(
                        "CREATE VIRTUAL TABLE IF NOT EXISTS semantic_vectors "
                        "USING vec0(chunk_id INTEGER PRIMARY KEY, embedding float[384])"
                    )
                )
                self.vector_available = True
                self._vector_load_error = None
            except Exception:
                # Embeddings are still retained in semantic_chunks and searched in-process.
                self.vector_available = False
                self.degraded_reasons.append(
                    "sqlite-vec unavailable; semantic search uses the portable fallback"
                )
            await self._ensure_compatibility_columns(connection)

    async def _ensure_compatibility_columns(self, connection) -> None:  # type: ignore[no-untyped-def]
        """Tiny additive migration for pre-release databases without Alembic."""
        rows = await connection.execute(text("PRAGMA table_info(ask_batches)"))
        existing = {str(row[1]) for row in rows}
        if "message_revisions" not in existing:
            await connection.execute(
                text(
                    "ALTER TABLE ask_batches ADD COLUMN message_revisions JSON "
                    "NOT NULL DEFAULT '{}'"
                )
            )
        if "remote_message_ids" not in existing:
            await connection.execute(
                text(
                    "ALTER TABLE ask_batches ADD COLUMN remote_message_ids JSON "
                    "NOT NULL DEFAULT '[]'"
                )
            )

        rows = await connection.execute(text("PRAGMA table_info(ask_runs)"))
        ask_run_columns = {str(row[1]) for row in rows}
        if "phase" not in ask_run_columns:
            await connection.execute(
                text(
                    "ALTER TABLE ask_runs ADD COLUMN phase VARCHAR(32) "
                    "NOT NULL DEFAULT 'queued'"
                )
            )
        if "draft_answer" not in ask_run_columns:
            await connection.execute(
                text(
                    "ALTER TABLE ask_runs ADD COLUMN draft_answer TEXT "
                    "NOT NULL DEFAULT ''"
                )
            )
        if "trace_sequence" not in ask_run_columns:
            await connection.execute(
                text(
                    "ALTER TABLE ask_runs ADD COLUMN trace_sequence INTEGER "
                    "NOT NULL DEFAULT 0"
                )
            )

        agent_run_columns: dict[str, str] = {
            "session_id": "VARCHAR(64)",
            "turn_index": "INTEGER NOT NULL DEFAULT 1",
            "provider": "VARCHAR(64) NOT NULL DEFAULT ''",
            "model": "VARCHAR(256) NOT NULL DEFAULT ''",
            "agent_version": "VARCHAR(32) NOT NULL DEFAULT 'agent-v2'",
            "prompt_version": "VARCHAR(32) NOT NULL DEFAULT 'prompt-v2'",
            "tool_schema_version": "VARCHAR(32) NOT NULL DEFAULT 'tools-v2'",
            "budget": "JSON NOT NULL DEFAULT '{}'",
            "artifacts": "JSON NOT NULL DEFAULT '[]'",
            "started_at": "DATETIME",
            "completed_at": "DATETIME",
            "metrics": "JSON NOT NULL DEFAULT '{}'",
        }
        for column_name, column_sql in agent_run_columns.items():
            if column_name not in ask_run_columns:
                await connection.execute(
                    text(f"ALTER TABLE ask_runs ADD COLUMN {column_name} {column_sql}")
                )

        tool_rows = await connection.execute(text("PRAGMA table_info(ask_tool_calls)"))
        tool_columns = {str(row[1]) for row in tool_rows}
        if tool_columns and "decision_round" not in tool_columns:
            await connection.execute(
                text(
                    "ALTER TABLE ask_tool_calls ADD COLUMN decision_round INTEGER "
                    "NOT NULL DEFAULT 0"
                )
            )

        # Every legacy Ask becomes an isolated one-turn Agent session. This preserves
        # its canonical answer/evidence without inventing conversation context.
        orphan_count = await connection.scalar(
            text("SELECT COUNT(*) FROM ask_runs WHERE session_id IS NULL")
        )
        if orphan_count:
            admin_id = await connection.scalar(text("SELECT id FROM admins ORDER BY id LIMIT 1"))
            if admin_id is not None:
                await connection.execute(
                    text(
                        "INSERT INTO agent_sessions "
                        "(id, admin_id, title, status, default_chat_id, default_start, "
                        "default_end, summary, summary_through_turn, summary_valid, turn_count, "
                        "last_activity_at, created_at, updated_at) "
                        "SELECT 'legacy-' || id, :admin_id, substr(question, 1, 40), 'active', "
                        "chat_id, requested_start, requested_end, '', 0, 1, 1, "
                        "COALESCE(updated_at, created_at, CURRENT_TIMESTAMP), "
                        "COALESCE(created_at, CURRENT_TIMESTAMP), "
                        "COALESCE(updated_at, created_at, CURRENT_TIMESTAMP) "
                        "FROM ask_runs WHERE session_id IS NULL"
                    ),
                    {"admin_id": int(admin_id)},
                )
                await connection.execute(
                    text(
                        "UPDATE ask_runs SET session_id = 'legacy-' || id, turn_index = 1 "
                        "WHERE session_id IS NULL"
                    )
                )

        await connection.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_session_turn_idx "
                "ON ask_runs(session_id, turn_index)"
            )
        )
        await connection.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_agent_runs_session_status "
                "ON ask_runs(session_id, status)"
            )
        )

        # Search is now an Agent tool, not a separately persisted product flow.
        await connection.execute(text("DROP TABLE IF EXISTS search_results"))
        await connection.execute(text("DROP TABLE IF EXISTS search_runs"))

    async def close(self) -> None:
        await self.engine.dispose()

    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.sessions() as session:
            yield session


def ensure_data_dirs(database_url: str, attachment_dir: Path) -> None:
    if database_url.startswith("sqlite") and ":memory:" not in database_url:
        path_text = database_url.split("///", 1)[-1]
        Path(path_text).parent.mkdir(parents=True, exist_ok=True)
    attachment_dir.mkdir(parents=True, exist_ok=True)
