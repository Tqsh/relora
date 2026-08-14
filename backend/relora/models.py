from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.sqlite import JSON
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSON, list[Any]: JSON}


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class AppSetting(Base, TimestampMixin):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    secret: Mapped[bool] = mapped_column(Boolean, default=False)


class Admin(Base, TimestampMixin):
    __tablename__ = "admins"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(128), unique=True)
    password_hash: Mapped[str] = mapped_column(String(512))
    disabled: Mapped[bool] = mapped_column(Boolean, default=False)


class AdminSession(Base):
    __tablename__ = "admin_sessions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    admin_id: Mapped[int] = mapped_column(ForeignKey("admins.id", ondelete="CASCADE"))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    csrf_hash: Mapped[str] = mapped_column(String(64))
    # Local single-user application: retained so a browser reload can recover the CSRF token.
    # It is never logged or exposed except to the authenticated session itself.
    csrf_token: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class TelegramState(Base, TimestampMixin):
    __tablename__ = "telegram_state"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    account_id: Mapped[str] = mapped_column(String(64), unique=True, default="default")
    status: Mapped[str] = mapped_column(String(32), default="disconnected")
    phone_hint: Mapped[str | None] = mapped_column(String(64))
    user_id: Mapped[int | None] = mapped_column(BigInteger)
    username: Mapped[str | None] = mapped_column(String(128))
    display_name: Mapped[str | None] = mapped_column(String(256))
    last_connected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_catch_up_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    update_state: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class Chat(Base, TimestampMixin):
    __tablename__ = "chats"
    __table_args__ = (
        UniqueConstraint("account_id", "peer_id", name="uq_chat_account_peer"),
        Index("ix_chats_activity", "account_id", "last_message_at"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[str] = mapped_column(String(64), default="default")
    peer_id: Mapped[int] = mapped_column(BigInteger)
    access_hash: Mapped[int | None] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(String(32), default="unknown")
    title: Mapped[str] = mapped_column(String(512), default="")
    username: Mapped[str | None] = mapped_column(String(128))
    photo_id: Mapped[int | None] = mapped_column(BigInteger)
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    muted: Mapped[bool] = mapped_column(Boolean, default=False)
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    bot: Mapped[bool] = mapped_column(Boolean, default=False)
    unread_count: Mapped[int] = mapped_column(Integer, default=0)
    top_message_id: Mapped[int | None] = mapped_column(BigInteger)
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    today_enabled: Mapped[bool] = mapped_column(Boolean, default=False)

    messages: Mapped[list[Message]] = relationship(back_populates="chat")


class Contact(Base, TimestampMixin):
    __tablename__ = "contacts"
    __table_args__ = (UniqueConstraint("account_id", "telegram_user_id", name="uq_contact"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[str] = mapped_column(String(64), default="default")
    telegram_user_id: Mapped[int] = mapped_column(BigInteger)
    name: Mapped[str] = mapped_column(String(512), default="")
    username: Mapped[str | None] = mapped_column(String(128))
    phone: Mapped[str | None] = mapped_column(String(64))
    bot: Mapped[bool] = mapped_column(Boolean, default=False)


class Message(Base, TimestampMixin):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint(
            "account_id", "peer_id", "telegram_message_id", name="uq_message_source_id"
        ),
        Index("ix_messages_chat_date", "chat_id", "sent_at"),
        Index("ix_messages_account_message", "account_id", "telegram_message_id"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[str] = mapped_column(String(64), default="default")
    chat_id: Mapped[int] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"))
    peer_id: Mapped[int] = mapped_column(BigInteger)
    telegram_message_id: Mapped[int] = mapped_column(BigInteger)
    sender_id: Mapped[int | None] = mapped_column(BigInteger)
    sender_name: Mapped[str | None] = mapped_column(String(512))
    text: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reply_to_message_id: Mapped[int | None] = mapped_column(BigInteger)
    grouped_id: Mapped[int | None] = mapped_column(BigInteger)
    outgoing: Mapped[bool] = mapped_column(Boolean, default=False)
    mentioned: Mapped[bool] = mapped_column(Boolean, default=False)
    media_kind: Mapped[str | None] = mapped_column(String(64))
    media: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    source_revision: Mapped[int] = mapped_column(Integer, default=1)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    chat: Mapped[Chat] = relationship(back_populates="messages")
    sources: Mapped[list[MessageSource]] = relationship(
        back_populates="message", cascade="all, delete-orphan"
    )
    attachments: Mapped[list[Attachment]] = relationship(
        back_populates="message", cascade="all, delete-orphan"
    )


class MessageSource(Base):
    __tablename__ = "message_sources"
    __table_args__ = (UniqueConstraint("message_id", "source", name="uq_message_source"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"))
    source: Mapped[str] = mapped_column(String(32))
    discovered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    message: Mapped[Message] = relationship(back_populates="sources")


class HistorySegment(Base, TimestampMixin):
    __tablename__ = "history_segments"
    __table_args__ = (
        UniqueConstraint(
            "account_id", "chat_id", "oldest_message_id", "newest_message_id",
            name="uq_history_segment_bounds",
        ),
        Index("ix_history_segments_chat", "account_id", "chat_id", "oldest_message_id"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[str] = mapped_column(String(64), default="default")
    chat_id: Mapped[int] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"))
    oldest_message_id: Mapped[int] = mapped_column(BigInteger)
    newest_message_id: Mapped[int] = mapped_column(BigInteger)
    oldest_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    newest_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reaches_oldest: Mapped[bool] = mapped_column(Boolean, default=False)
    reaches_latest: Mapped[bool] = mapped_column(Boolean, default=False)
    source: Mapped[str] = mapped_column(String(32), default="history_page")


class Tombstone(Base):
    __tablename__ = "tombstones"
    __table_args__ = (
        UniqueConstraint("account_id", "peer_id", "telegram_message_id", name="uq_tombstone"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[str] = mapped_column(String(64), default="default")
    peer_id: Mapped[int | None] = mapped_column(BigInteger)
    telegram_message_id: Mapped[int] = mapped_column(BigInteger)
    deleted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    reason: Mapped[str] = mapped_column(String(64), default="upstream_deleted")


class Attachment(Base, TimestampMixin):
    __tablename__ = "attachments"
    __table_args__ = (Index("ix_attachments_lru", "cached", "last_accessed_at"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(64), default="document")
    file_name: Mapped[str | None] = mapped_column(String(512))
    mime_type: Mapped[str | None] = mapped_column(String(256))
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    telegram_file_id: Mapped[str | None] = mapped_column(String(1024))
    file_reference: Mapped[bytes | None] = mapped_column(LargeBinary)
    local_path: Mapped[str | None] = mapped_column(String(2048))
    cached: Mapped[bool] = mapped_column(Boolean, default=False)
    last_accessed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    message: Mapped[Message] = relationship(back_populates="attachments")


class SemanticChunk(Base, TimestampMixin):
    __tablename__ = "semantic_chunks"
    __table_args__ = (Index("ix_semantic_chunks_chat", "chat_id", "segment_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chat_id: Mapped[int] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"))
    segment_id: Mapped[int] = mapped_column(ForeignKey("history_segments.id", ondelete="CASCADE"))
    first_message_id: Mapped[int] = mapped_column(BigInteger)
    last_message_id: Mapped[int] = mapped_column(BigInteger)
    text: Mapped[str] = mapped_column(Text)
    message_ids: Mapped[list[Any]] = mapped_column(JSON, default=list)
    embedding: Mapped[bytes | None] = mapped_column(LargeBinary)
    embedding_model: Mapped[str | None] = mapped_column(String(256))
    source_revision: Mapped[int] = mapped_column(Integer, default=1)


class Job(Base, TimestampMixin):
    __tablename__ = "jobs"
    __table_args__ = (Index("ix_jobs_ready", "status", "run_after"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32), default="queued")
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    run_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)


class AgentSession(Base, TimestampMixin):
    __tablename__ = "agent_sessions"
    __table_args__ = (
        Index("ix_agent_sessions_admin_activity", "admin_id", "last_activity_at"),
        Index("ix_agent_sessions_status", "admin_id", "status"),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    admin_id: Mapped[int] = mapped_column(ForeignKey("admins.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(32), default="active")
    default_chat_id: Mapped[int | None] = mapped_column(
        ForeignKey("chats.id", ondelete="SET NULL")
    )
    default_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    default_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    summary: Mapped[str] = mapped_column(Text, default="")
    summary_through_turn: Mapped[int] = mapped_column(Integer, default=0)
    summary_valid: Mapped[bool] = mapped_column(Boolean, default=True)
    turn_count: Mapped[int] = mapped_column(Integer, default=0)
    last_activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AgentRun(Base, TimestampMixin):
    __tablename__ = "ask_runs"
    __table_args__ = (
        UniqueConstraint("session_id", "turn_index", name="uq_agent_session_turn"),
        Index("ix_agent_runs_session_status", "session_id", "status"),
        Index("ix_agent_runs_started", "started_at"),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str | None] = mapped_column(
        ForeignKey("agent_sessions.id", ondelete="CASCADE"), nullable=True
    )
    turn_index: Mapped[int] = mapped_column(Integer, default=1)
    question: Mapped[str] = mapped_column(Text)
    chat_id: Mapped[int | None] = mapped_column(ForeignKey("chats.id", ondelete="SET NULL"))
    requested_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    requested_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    max_scan_messages: Mapped[int] = mapped_column(Integer, default=5000)
    llm_batch_messages: Mapped[int] = mapped_column(Integer, default=100)
    status: Mapped[str] = mapped_column(String(32), default="queued")
    # ``status`` remains the public outcome/state used by the legacy Ask API.  Phase
    # is intentionally separate: it drives the Agent activity UI while a run moves
    # through planning, retrieval, claim validation, and answer rendering.
    phase: Mapped[str] = mapped_column(String(32), default="queued")
    answer: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    draft_answer: Mapped[str] = mapped_column(Text, default="")
    coverage: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    remaining_cursor: Mapped[str | None] = mapped_column(String(512))
    scanned_messages: Mapped[int] = mapped_column(Integer, default=0)
    trace_sequence: Mapped[int] = mapped_column(Integer, default=0)
    provider: Mapped[str] = mapped_column(String(64), default="")
    model: Mapped[str] = mapped_column(String(256), default="")
    agent_version: Mapped[str] = mapped_column(String(32), default="agent-v2")
    prompt_version: Mapped[str] = mapped_column(String(32), default="prompt-v2")
    tool_schema_version: Mapped[str] = mapped_column(String(32), default="tools-v2")
    budget: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    artifacts: Mapped[list[Any]] = mapped_column(JSON, default=list)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    metrics: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text)


# Internal compatibility alias while legacy implementation helpers are incrementally
# retired. Public HTTP schemas and routes use Agent terminology exclusively.
AskRun = AgentRun


class AskBatch(Base, TimestampMixin):
    __tablename__ = "ask_batches"
    __table_args__ = (UniqueConstraint("run_id", "batch_index", name="uq_ask_batch"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("ask_runs.id", ondelete="CASCADE"))
    batch_index: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(32), default="queued")
    message_ids: Mapped[list[Any]] = mapped_column(JSON, default=list)
    message_revisions: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    remote_message_ids: Mapped[list[Any]] = mapped_column(JSON, default=list)
    token_estimate: Mapped[int] = mapped_column(Integer, default=0)
    findings: Mapped[list[Any]] = mapped_column(JSON, default=list)
    error: Mapped[str | None] = mapped_column(Text)


class Evidence(Base, TimestampMixin):
    __tablename__ = "evidence"
    __table_args__ = (UniqueConstraint("run_id", "message_id", name="uq_evidence_run_message"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("ask_runs.id", ondelete="CASCADE"))
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"))
    telegram_revision: Mapped[int] = mapped_column(Integer)
    quote: Mapped[str] = mapped_column(Text, default="")
    claim_ids: Mapped[list[Any]] = mapped_column(JSON, default=list)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)


class AskToolCall(Base, TimestampMixin):
    """A sanitized, resumable record of an Agent tool invocation.

    Full Telegram responses and provider reasoning are deliberately not represented
    by this model.  ``result_summary`` is restricted to safe counters/coverage data;
    message and chat details are referenced through the evidence tables.
    """

    __tablename__ = "ask_tool_calls"
    __table_args__ = (
        UniqueConstraint("run_id", "call_index", name="uq_ask_tool_call_index"),
        UniqueConstraint("run_id", "call_id", name="uq_ask_tool_call_id"),
        Index("ix_ask_tool_calls_status", "run_id", "status"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("ask_runs.id", ondelete="CASCADE"))
    call_id: Mapped[str] = mapped_column(String(128))
    call_index: Mapped[int] = mapped_column(Integer)
    decision_round: Mapped[int] = mapped_column(Integer, default=0)
    tool_name: Mapped[str] = mapped_column(String(64))
    arguments: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    arguments_hash: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(32), default="queued")
    evidence_refs: Mapped[list[Any]] = mapped_column(JSON, default=list)
    result_summary: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    next_cursor: Mapped[str | None] = mapped_column(String(512))
    error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AgentModelCall(Base, TimestampMixin):
    __tablename__ = "agent_model_calls"
    __table_args__ = (
        Index("ix_agent_model_calls_run", "run_id", "call_index"),
        Index("ix_agent_model_calls_filter", "provider", "model", "status", "created_at"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("ask_runs.id", ondelete="CASCADE"))
    call_index: Mapped[int] = mapped_column(Integer)
    phase: Mapped[str] = mapped_column(String(32))
    provider: Mapped[str] = mapped_column(String(64), default="")
    model: Mapped[str] = mapped_column(String(256), default="")
    status: Mapped[str] = mapped_column(String(32), default="started")
    finish_reason: Mapped[str | None] = mapped_column(String(64))
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    streaming: Mapped[bool] = mapped_column(Boolean, default=False)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(String(128))


class AskTraceEvent(Base):
    """Durable, user-safe Ask activity emitted over the replayable SSE stream."""

    __tablename__ = "ask_trace_events"
    __table_args__ = (
        UniqueConstraint("run_id", "sequence", name="uq_ask_trace_sequence"),
        Index("ix_ask_trace_events_replay", "run_id", "sequence"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("ask_runs.id", ondelete="CASCADE"))
    sequence: Mapped[int] = mapped_column(Integer)
    event_type: Mapped[str] = mapped_column(String(64))
    phase: Mapped[str] = mapped_column(String(32), default="queued")
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ChatEvidence(Base, TimestampMixin):
    """A point-in-time chat/profile snapshot used to support an Ask claim."""

    __tablename__ = "chat_evidence"
    __table_args__ = (
        UniqueConstraint("run_id", "evidence_ref", name="uq_chat_evidence_ref"),
        Index("ix_chat_evidence_run_chat", "run_id", "chat_id"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("ask_runs.id", ondelete="CASCADE"))
    chat_id: Mapped[int | None] = mapped_column(
        ForeignKey("chats.id", ondelete="SET NULL"), nullable=True
    )
    evidence_ref: Mapped[str] = mapped_column(String(128))
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    claim_ids: Mapped[list[Any]] = mapped_column(JSON, default=list)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    stale: Mapped[bool] = mapped_column(Boolean, default=False)


class TodayItem(Base, TimestampMixin):
    __tablename__ = "today_items"
    __table_args__ = (
        UniqueConstraint("local_date", "section", "message_id", name="uq_today_item"),
        Index("ix_today_items_date", "local_date", "section", "rank"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    local_date: Mapped[str] = mapped_column(String(10))
    section: Mapped[str] = mapped_column(String(32))
    message_id: Mapped[int | None] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"))
    chat_id: Mapped[int] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"))
    rank: Mapped[float] = mapped_column(default=0.0)
    title: Mapped[str] = mapped_column(String(512), default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
