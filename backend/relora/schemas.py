from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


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


class SearchFilters(ApiModel):
    chat_id: int | None = None
    sender_id: int | None = None
    start: datetime | None = None
    end: datetime | None = None
    attachment_type: str | None = None


class SearchRequest(ApiModel):
    query: str = Field(min_length=1, max_length=512)
    filters: SearchFilters = Field(default_factory=SearchFilters)
    remote_limit: int | None = Field(default=None, ge=1, le=1000)


class SearchRunView(ApiModel):
    id: str
    query: str
    status: str
    results: list[MessageView]
    coverage: Coverage
    error: str | None = None


class AskRequest(ApiModel):
    question: str = Field(min_length=1, max_length=4000)
    chat_id: int | None = None
    start: datetime | None = None
    end: datetime | None = None
    max_scan_messages: int | None = Field(default=None, ge=1, le=50000)
    llm_batch_messages: int | None = Field(default=None, ge=1, le=100)


class EvidenceView(ApiModel):
    id: int
    message_id: int
    quote: str
    claim_ids: list[Any]
    deleted: bool
    telegram_revision: int
    message: MessageView | None = None


class AskRunView(ApiModel):
    id: str
    question: str
    status: str
    answer: dict[str, Any]
    coverage: Coverage
    evidence: list[EvidenceView] = Field(default_factory=list)
    error: str | None = None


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
    ai_provider: Literal["disabled", "ollama", "openai-compatible"] | None = None
    ai_model: str | None = Field(default=None, max_length=256)
    embedding_provider: Literal[
        "disabled", "fastembed", "ollama", "openai-compatible"
    ] | None = None
    embedding_model: str | None = Field(default=None, max_length=256)
    today_sources: list[int] | None = None
