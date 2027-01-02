"""Application settings loaded from environment variables / .env."""
from __future__ import annotations

from functools import lru_cache
from typing import Any

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or unsafe."""


def _clean_env_value(v: Any) -> str:
    """Strip whitespace and accidental surrounding quotes from an env value."""
    v = "" if v is None else str(v).strip()
    for q in ('"', "'"):
        if len(v) >= 2 and v[0] == q and v[-1] == q:
            v = v[1:-1].strip()
    return v.strip('"').strip("'").strip()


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

    # Optional: Supabase Storage for product photo uploads (admin page). App starts fine if unset.
    supabase_url: str = Field(default="", alias="SUPABASE_URL")
    supabase_service_role_key: str = Field(default="", alias="SUPABASE_SERVICE_ROLE_KEY")
    supabase_storage_bucket: str = Field(default="product", alias="SUPABASE_STORAGE_BUCKET")
    supabase_private_bucket: str = Field(default="", alias="SUPABASE_PRIVATE_BUCKET")
    max_upload_mb: int = Field(default=5, alias="MAX_UPLOAD_MB")

    # Optional: token for GET /api/admin/reports/summary via X-Report-Token (disabled when unset).
    report_api_token: str = Field(default="", alias="REPORT_API_TOKEN")

    # Optional (UO-20): AI Vision / OCR for receipt & document scanning. App starts fine if unset.
    gemini_api_key: str = Field(default="", alias="GEMINI_API_KEY")
    gemini_model: str = Field(default="gemini-3.5-flash-lite", alias="GEMINI_MODEL")
    ai_daily_limit: int = Field(default=50, alias="AI_DAILY_LIMIT")
    openai_api_key: str = Field(default="", alias="OPENAI_API_KEY")
    openai_model: str = Field(default="gpt-4o-mini", alias="OPENAI_MODEL")
    ocr_provider: str = Field(default="auto", alias="OCR_PROVIDER")
    # Optional (UO-26): Effective start date for personal expense summaries (YYYY-MM-DD, Bangkok TZ).
    expense_start_date: str = Field(default="2026-12-24", alias="EXPENSE_START_DATE")
    # Optional (UO-34): Fallback PromptPay receiving ID/name when not yet configured in DB.
    promptpay_id: str = Field(default="", alias="PROMPTPAY_ID")
    promptpay_name: str = Field(default="", alias="PROMPTPAY_NAME")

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

    @field_validator("supabase_url")
    @classmethod
    def _strip_supabase_slash(cls, v: str) -> str:
        return _clean_env_value(v).rstrip("/")

    @field_validator("gemini_api_key", "openai_api_key", "gemini_model", "openai_model", "ocr_provider")
    @classmethod
    def _strip_ocr_quotes(cls, v: str) -> str:
        return _clean_env_value(v)

    @field_validator("expense_start_date")
    @classmethod
    def _validate_expense_start_date(cls, v: str) -> str:
        from datetime import date as _date
        cleaned = _clean_env_value(v)
        if not cleaned:
            return "2026-12-24"
        try:
            return _date.fromisoformat(cleaned).isoformat()
        except ValueError:
            return "2026-12-24"

    @field_validator("supabase_service_role_key", "supabase_storage_bucket", "supabase_private_bucket")
    @classmethod
    def _strip_supabase_quotes(cls, v: str) -> str:
        return _clean_env_value(v)

    @property
    def supabase_url_problem(self) -> str:
        """Thai error message when SUPABASE_URL is set but malformed, else empty string."""
        url = (self.supabase_url or "").strip()
        if not url:
            return ""
        if "supabase.com/dashboard" in url.lower():
            return "ค่า SUPABASE_URL ผิด: กรุณาใช้ Project URL แบบ https://<project>.supabase.co ไม่ใช่ลิงก์หน้า Dashboard"
        if not url.startswith("https://"):
            return "ค่า SUPABASE_URL ต้องขึ้นต้นด้วย https:// เช่น https://<project>.supabase.co"
        return ""

    @property
    def storage_upload_enabled(self) -> bool:
        """True when direct photo upload to Supabase Storage is configured."""
        return bool(
            self.supabase_url.strip()
            and self.supabase_service_role_key.strip()
            and (self.supabase_storage_bucket or "").strip()
        )

    @property
    def effective_ocr_provider(self) -> str:
        """'gemini' | 'openai' | '' (no AI key configured / selected provider key missing)."""
        g = bool((self.gemini_api_key or "").strip())
        o = bool((self.openai_api_key or "").strip())
        p = (self.ocr_provider or "auto").strip().lower()
        if p == "gemini":
            return "gemini" if g else ""
        if p == "openai":
            return "openai" if o else ""
        if g:
            return "gemini"
        if o:
            return "openai"
        return ""

    @property
    def max_upload_bytes(self) -> int:
        return max(1, int(self.max_upload_mb or 5)) * 1024 * 1024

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
