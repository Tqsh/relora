from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Environment-backed runtime defaults; UI-managed secrets live separately."""

    model_config = SettingsConfigDict(
        env_prefix="RELORA_", env_file=".env", extra="ignore"
    )

    data_dir: Path = Path("data")
    database_url: str | None = None
    host: str = "127.0.0.1"
    port: int = 8000
    frontend_origin: str = "http://127.0.0.1:5173"
    session_ttl_hours: int = 24 * 30
    cookie_secure: bool = False
    telegram_api_id: int | None = None
    telegram_api_hash: str | None = Field(default=None, repr=False)
    telegram_proxy: str | None = None
    telegram_session_name: str = "telegram"
    remote_search_limit: int = 200
    max_scan_messages: int = 5000
    llm_batch_messages: int = 100
    llm_context_tokens: int = 16384
    attachment_cache_bytes: int = 2 * 1024 * 1024 * 1024
    ai_provider: str = "disabled"
    ai_base_url: str | None = None
    ai_api_key: str | None = Field(default=None, repr=False)
    ai_chat_model: str | None = None
    ai_embedding_provider: str = "fastembed"
    ai_embedding_model: str | None = (
        "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
    )

    @field_validator("host")
    @classmethod
    def loopback_only(cls, value: str) -> str:
        if value not in {"127.0.0.1", "::1", "localhost"}:
            raise ValueError("Relora development server must bind to loopback")
        return value

    @property
    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite+aiosqlite:///{(self.data_dir / 'relora.db').as_posix()}"

    @property
    def telegram_session_path(self) -> Path:
        return self.data_dir / "sessions" / self.telegram_session_name

    @property
    def attachment_dir(self) -> Path:
        return self.data_dir / "attachments"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
