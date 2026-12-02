"""Application configuration via environment variables."""

from __future__ import annotations

from functools import lru_cache
from typing import Optional

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Database
    database_url: str = Field(default="sqlite:///./tally_local.db")
    readonly_database_url: Optional[str] = Field(default=None)

    # Sync API & Server
    sync_api_key: str = Field(default="dev-sync-secret-change-me")
    api_host: str = Field(default="0.0.0.0")
    api_port: int = Field(default=8000)

    # Google Gemini API (Free Tier supported — fast low-latency default)
    gemini_api_key: str = Field(default="")
    gemini_model: str = Field(default="gemini-3.5-flash-lite")
    gemini_fallback_model: str = Field(default="gemini-3.6-flash")

    # Telegram Bot
    telegram_bot_token: str = Field(default="")
    allowed_telegram_ids: str = Field(default="")
    run_bot_with_api: bool = Field(default=False)
    webhook_base_url: Optional[str] = Field(default=None)

    @field_validator("database_url", "sync_api_key", "gemini_api_key", "telegram_bot_token", mode="before")
    @classmethod
    def _strip_secret_whitespace(cls, v):
        if isinstance(v, str):
            cleaned = v.strip()
            return cleaned
        return v

    @field_validator("database_url", mode="after")
    @classmethod
    def _fallback_if_empty_db_url(cls, v: str) -> str:
        return v if v else "sqlite:///./tally_local.db"

    # Financial Year & Locale
    fy_start_month: int = Field(default=4)
    fy_start_day: int = Field(default=1)
    default_currency: str = Field(default="INR")
    timezone: str = Field(default="Asia/Kolkata")

    @property
    def allowed_telegram_id_set(self) -> set[int]:
        ids: set[int] = set()
        for raw in self.allowed_telegram_ids.split(","):
            raw = raw.strip()
            if raw.isdigit():
                ids.add(int(raw))
        return ids

    @property
    def is_postgres(self) -> bool:
        return self.database_url.startswith("postgresql")


@lru_cache
def get_settings() -> Settings:
    return Settings()
