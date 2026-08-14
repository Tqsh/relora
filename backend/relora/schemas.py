from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator


class ApiModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class TimeRange(ApiModel):
    start: datetime | None = None
    end: datetime | None = None


class Coverage(ApiModel):
    mode: str
    complete: bool = False
    scanned_messages: int = 0
    cached_messages: int = 0
    remote_messages: int = 0
    requested_time_range: TimeRange | None = None
    actual_time_range: TimeRange | None = None
    remaining_cursor: str | None = None
    limitations: list[str] = Field(default_factory=list)


class MessageView(ApiModel):
    id: int
    chat_id: int
    peer_id: int
    telegram_message_id: int
    sender_id: int | None
    sender_name: str | None
    text: str | None
    sent_at: datetime
    edited_at: datetime | None
    outgoing: bool
    mentioned: bool
    reply_to_message_id: int | None
    media_kind: str | None
    media: dict[str, Any]
    deleted_at: datetime | None
    source_revision: int
    chat_title: str = ""
    origin: str | None = None
    score: float | None = None


class MessagePage(ApiModel):
    items: list[MessageView]
    next_cursor: str | None
    coverage: Coverage


class HydrateRequest(ApiModel):
    mode: Literal["latest", "before", "context"] = "latest"
    direction: Literal["latest", "older", "context"] | None = None
    before_message_id: int | None = None
    around_message_id: int | None = None
    cursor: str | None = None
    message_id: int | None = None
    local_message_id: int | None = None
    limit: int = Field(default=50, ge=1, le=200)

    @property
    def resolved_mode(self) -> str:
        if self.direction:
            return "before" if self.direction == "older" else self.direction
        return self.mode

    @property
    def resolved_before(self) -> int | None:
        if self.before_message_id is not None:
            return self.before_message_id
        if self.cursor:
            try:
                return int(self.cursor)
            except ValueError as exc:
                raise ValueError("hydrate cursor must be a Telegram message ID") from exc
        return None

    @property
    def resolved_around(self) -> int | None:
        return self.around_message_id if self.around_message_id is not None else self.message_id


class AgentSessionCreate(ApiModel):
    title: str | None = Field(default=None, max_length=160)
    default_chat_id: int | None = None
    default_start: datetime | None = None
    default_end: datetime | None = None

    @field_validator("default_end")
    @classmethod
    def validate_default_range(cls, value: datetime | None, info):  # type: ignore[no-untyped-def]
        start = info.data.get("default_start")
        if value and start and value < start:
            raise ValueError("default_end must not precede default_start")
        return value


class AgentSessionPatch(ApiModel):
    title: str | None = Field(default=None, min_length=1, max_length=160)
    status: Literal["active", "archived"] | None = None
    default_chat_id: int | None = None
    default_start: datetime | None = None
    default_end: datetime | None = None

    @field_validator("default_end")
    @classmethod
    def validate_default_range(cls, value: datetime | None, info):  # type: ignore[no-untyped-def]
        start = info.data.get("default_start")
        if value and start and value < start:
            raise ValueError("default_end must not precede default_start")
        return value


class AgentSessionView(ApiModel):
    id: str
    title: str
    status: Literal["active", "archived"]
    default_chat_id: int | None = None
    default_start: datetime | None = None
    default_end: datetime | None = None
    summary_through_turn: int = 0
    turn_count: int = 0
    last_activity_at: datetime
    created_at: datetime
    updated_at: datetime


class AgentTurnCreate(ApiModel):
    question: str = Field(min_length=1, max_length=4000)
    chat_id: int | None = None
    start: datetime | None = None
    end: datetime | None = None
    max_scan_messages: int | None = Field(default=None, ge=1, le=50000)
    llm_batch_messages: int | None = Field(default=None, ge=1, le=100)

    @field_validator("end")
    @classmethod
    def validate_range(cls, value: datetime | None, info):  # type: ignore[no-untyped-def]
        start = info.data.get("start")
        if value and start and value < start:
            raise ValueError("end must not precede start")
        return value


class MessageQueryFilters(ApiModel):
    chat_id: int | None = None
    sender_id: int | None = None
    start: datetime | None = None
    end: datetime | None = None
    attachment_type: str | None = None


class EvidenceView(ApiModel):
    kind: Literal["message"] = "message"
    id: int
    evidence_ref: str = ""
    message_id: int
    quote: str
    claim_ids: list[Any]
    deleted: bool
    telegram_revision: int
    message: MessageView | None = None

    def model_post_init(self, _context: Any) -> None:
        if not self.evidence_ref:
            # Agent citations refer to the stable local Message ID, not the
            # run-specific Evidence row ID.
            self.evidence_ref = f"message:{self.message_id}"


class ChatEvidenceView(ApiModel):
    kind: Literal["chat"] = "chat"
    id: int
    evidence_ref: str = ""
    chat_id: int | None = None
    title: str = ""
    snapshot: dict[str, Any] = Field(default_factory=dict)
    claim_ids: list[Any] = Field(default_factory=list)
    stale: bool = False
    observed_at: datetime

    def model_post_init(self, _context: Any) -> None:
        if not self.evidence_ref:
            self.evidence_ref = f"chat:{self.id}"
        if not self.title:
            self.title = str(self.snapshot.get("title") or "")


AskEvidenceView = Annotated[
    EvidenceView | ChatEvidenceView,
    Field(discriminator="kind"),
]


class AgentToolCallView(ApiModel):
    id: int
    call_id: str
    call_index: int
    decision_round: int = 0
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    status: str
    evidence_refs: list[str] = Field(default_factory=list)
    result_summary: dict[str, Any] = Field(default_factory=dict)
    next_cursor: str | None = None
    error: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None


class AgentTraceEventView(ApiModel):
    v: Literal[1] = 1
    run_id: str
    seq: int
    type: str
    phase: str
    at: datetime
    data: dict[str, Any] = Field(default_factory=dict)


class AgentRunView(ApiModel):
    id: str
    session_id: str
    turn_index: int
    question: str
    status: str
    phase: str = "queued"
    answer: dict[str, Any]
    draft_answer: str = ""
    coverage: Coverage
    evidence: list[AskEvidenceView] = Field(default_factory=list)
    activities: list[AgentTraceEventView] = Field(default_factory=list)
    trace_sequence: int = 0
    artifacts: list[dict[str, Any]] = Field(default_factory=list)
    provider: str = ""
    model: str = ""
    started_at: datetime | None = None
    completed_at: datetime | None = None
    metrics: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None


class AgentLogListItem(ApiModel):
    run_id: str
    session_id: str
    turn_index: int
    question: str
    answer: str = ""
    status: str
    provider: str = ""
    model: str = ""
    started_at: datetime | None = None
    completed_at: datetime | None = None
    duration_ms: int | None = None
    tool_calls: int = 0
    model_calls: int = 0
    error: str | None = None


class AgentLogDetail(ApiModel):
    run: AgentRunView
    tools: list[AgentToolCallView] = Field(default_factory=list)
    model_calls: list[dict[str, Any]] = Field(default_factory=list)


# Private compatibility names for implementation helpers. They are not exposed by
# legacy HTTP routes.
AskRequest = AgentTurnCreate
AskRunView = AgentRunView
AskToolCallView = AgentToolCallView
AskTraceEventView = AgentTraceEventView


class SetupAdminRequest(ApiModel):
    username: str = Field(default="admin", min_length=1, max_length=128)
    password: str = Field(min_length=10, max_length=256)


class LoginRequest(ApiModel):
    username: str = "admin"
    password: str


class SessionView(ApiModel):
    authenticated: bool
    username: str | None = None
    csrf_token: str | None = None


class TelegramCodeRequest(ApiModel):
    phone: str = Field(min_length=5, max_length=32)


class TelegramVerifyRequest(ApiModel):
    code: str = Field(min_length=3, max_length=16)


class TelegramPasswordRequest(ApiModel):
    password: str = Field(min_length=1, max_length=256)


class CacheClearRequest(ApiModel):
    chat_id: int | None = None
    start: datetime | None = None
    end: datetime | None = None
    attachments_only: bool = False

    @field_validator("end")
    @classmethod
    def validate_range(cls, value: datetime | None, info):  # type: ignore[no-untyped-def]
        start = info.data.get("start")
        if value and start and value < start:
            raise ValueError("end must not precede start")
        return value


class UiSettingsPatch(ApiModel):
    theme: Literal["system", "light", "dark"] | None = None
    today_include_muted: bool | None = None
    today_include_archived: bool | None = None
    remote_search_limit: int | None = Field(default=None, ge=1, le=1000)
    max_scan_messages: int | None = Field(default=None, ge=1, le=50000)
    llm_batch_messages: int | None = Field(default=None, ge=1, le=100)
    cache_limit_bytes: int | None = Field(default=None, ge=0)
    ai_enabled: bool | None = None
    ai_provider: Literal["disabled", "ollama", "openai-compatible", "deepseek"] | None = None
    ai_model: str | None = Field(default=None, max_length=256)
    # Write-only. The settings response deliberately exposes only a configured bit.
    ai_api_key: SecretStr | None = None
    clear_ai_api_key: bool | None = None
    embedding_provider: Literal[
        "disabled", "fastembed", "ollama", "openai-compatible"
    ] | None = None
    embedding_model: str | None = Field(default=None, max_length=256)
    today_sources: list[int] | None = None

    @field_validator("ai_api_key", mode="before")
    @classmethod
    def empty_api_key_is_omitted(cls, value):  # type: ignore[no-untyped-def]
        if isinstance(value, str) and not value.strip():
            return None
        return value.strip() if isinstance(value, str) else value
