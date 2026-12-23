"""Application settings loaded from environment variables / .env."""
from __future__ import annotations

from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or unsafe."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = Field(default="", alias="DATABASE_URL")
    line_channel_secret: str = Field(default="", alias="LINE_CHANNEL_SECRET")
    line_channel_access_token: str = Field(default="", alias="LINE_CHANNEL_ACCESS_TOKEN")
    liff_id: str = Field(default="", alias="LIFF_ID")
    liff_channel_id: str = Field(default="", alias="LIFF_CHANNEL_ID")
    action_signing_secret: str = Field(default="", alias="ACTION_SIGNING_SECRET")
    session_ttl_hours: int = Field(default=24 * 30, alias="SESSION_TTL_HOURS")
    public_base_url: str = Field(default="http://localhost:8000", alias="PUBLIC_BASE_URL")

    # Optional tuning
    action_token_ttl_seconds: int = Field(default=600, alias="ACTION_TOKEN_TTL_SECONDS")
    db_pool_min: int = Field(default=1, alias="DB_POOL_MIN")
    db_pool_max: int = Field(default=5, alias="DB_POOL_MAX")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    @field_validator("public_base_url")
    @classmethod
    def _strip_slash(cls, v: str) -> str:
        return v.rstrip("/")

    def validate_required(self) -> None:
        """Fail fast with a clear message when required settings are missing/unsafe."""
        missing = [
            name
            for name, value in (
                ("DATABASE_URL", self.database_url),
                ("LINE_CHANNEL_SECRET", self.line_channel_secret),
                ("LINE_CHANNEL_ACCESS_TOKEN", self.line_channel_access_token),
                ("LIFF_ID", self.liff_id),
                ("ACTION_SIGNING_SECRET", self.action_signing_secret),
            )
            if not value or not value.strip()
        ]
        if missing:
            raise ConfigError("Missing required environment variables: " + ", ".join(missing))
        if len(self.action_signing_secret) < 32:
            raise ConfigError("ACTION_SIGNING_SECRET must be at least 32 characters (use: openssl rand -hex 32)")
        if self.session_ttl_hours <= 0:
            raise ConfigError("SESSION_TTL_HOURS must be a positive integer")
        if self.action_token_ttl_seconds <= 0:
            raise ConfigError("ACTION_TOKEN_TTL_SECONDS must be a positive integer")

    @property
    def effective_liff_channel_id(self) -> str:
        """LINE Login channel id used to verify LIFF ID tokens (defaults to the numeric prefix of LIFF_ID)."""
        if self.liff_channel_id.strip():
            return self.liff_channel_id.strip()
        return self.liff_id.split("-", 1)[0]

    @property
    def liff_url(self) -> str:
        return f"https://liff.line.me/{self.liff_id}" if self.liff_id else f"{self.public_base_url}/liff/login"


@lru_cache
def get_settings() -> Settings:
    return Settings()
