import json
import logging
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

DEV_SECRET = "dev-secret-change-in-production"
_INSECURE_SECRETS = {"", DEV_SECRET, "dev-secret-change-me", "change-this-to-a-long-random-string"}


class Settings(BaseSettings):
    # ── LLM providers ─────────────────────────────────────────────────────────
    gemini_api_key: str = "missing"
    # Used for text AND vision. Override with GEMINI_MODEL.
    gemini_model: str = "gemini-2.5-flash"

    openrouter_api_key: str = "missing"
    openrouter_model: str = "meta-llama/llama-3.1-8b-instruct"
    # Fallback for image extraction; must accept image input.
    openrouter_vision_model: str = "openai/gpt-4o-mini"

    llm_timeout_seconds: float = 60.0
    llm_max_retries: int = 2          # per provider, for 429 / 5xx

    # ── Storage ───────────────────────────────────────────────────────────────
    database_url: str = "sqlite+aiosqlite:///./sheetagent.db"
    redis_url: str = "redis://redis:6379/0"

    # ── Security ──────────────────────────────────────────────────────────────
    secret_key: str = DEV_SECRET
    access_token_expire_minutes: int = 1440
    # JSON array or comma-separated list. Read via `cors_origin_list`.
    cors_origins: str = (
        "http://localhost,http://localhost:3000,http://localhost:5173,http://localhost:8080"
    )

    workspace_path: Path = Path("/app/workspace")
    log_level: str = "INFO"
    environment: str = "development"

    rate_limit_per_minute: int = 30
    max_file_size_mb: int = 50

    # ── Behaviour ─────────────────────────────────────────────────────────────
    # When true, show the theme + chart pickers before every new workbook.
    # When false (default), use stated/remembered preferences or defaults.
    ask_style_before_create: bool = False
    # Legacy LangGraph / phase routes (/api/agent, /api/p2, /api/ocr,
    # /api/memory, /api/workspace). The web UI does not use them.
    enable_legacy_api: bool = False
    chat_history_turns: int = 12

    sentry_dsn: Optional[str] = None

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @field_validator("database_url")
    @classmethod
    def fix_db_url(cls, v: str) -> str:
        value = v.strip()

        if value.startswith("postgres://"):
            value = value.replace("postgres://", "postgresql+asyncpg://", 1)
        elif value.startswith("postgresql://"):
            value = value.replace("postgresql://", "postgresql+asyncpg://", 1)

        if not value.startswith("postgresql+asyncpg://"):
            return value

        parts = urlsplit(value)
        normalized_query = []
        for key, query_value in parse_qsl(parts.query, keep_blank_values=True):
            lowered_key = key.lower()
            if lowered_key == "sslmode":
                normalized_query.append(("ssl", query_value))
            elif lowered_key == "channel_binding":
                continue
            else:
                normalized_query.append((key, query_value))

        return urlunsplit(parts._replace(query=urlencode(normalized_query)))

    @field_validator("redis_url")
    @classmethod
    def fix_redis_url(cls, v: str) -> str:
        value = v.strip()

        if value.startswith("redis-cli"):
            _, _, candidate = value.partition("-u")
            value = candidate.strip() or value

        if "upstash.io" in value and value.startswith("redis://"):
            value = value.replace("redis://", "rediss://", 1)

        return value

    @model_validator(mode="after")
    def check_production_safety(self):
        if self.is_production:
            if self.secret_key.strip() in _INSECURE_SECRETS or len(self.secret_key) < 32:
                raise ValueError(
                    "SECRET_KEY must be set to a random value of at least 32 characters "
                    "when ENVIRONMENT=production. Generate one with: "
                    "python -c \"import secrets; print(secrets.token_urlsafe(48))\""
                )
            if "*" in self.cors_origin_list:
                logger.warning("CORS_ORIGINS contains '*' in production; restrict it to your domains.")
        return self

    @property
    def cors_origin_list(self) -> list[str]:
        """Accept a JSON array or a comma-separated string."""
        raw = (self.cors_origins or "").strip()
        if raw.startswith("["):
            try:
                return [str(o).strip() for o in json.loads(raw) if str(o).strip()]
            except json.JSONDecodeError:
                raw = raw.strip("[]")
        return [o.strip().strip("\"'") for o in raw.split(",") if o.strip().strip("\"'")]

    @property
    def is_production(self) -> bool:
        return self.environment.lower() == "production"

    @property
    def max_file_size_bytes(self) -> int:
        return self.max_file_size_mb * 1024 * 1024

    def get_workspace_subdir(self, name: str) -> Path:
        p = self.workspace_path / name
        p.mkdir(parents=True, exist_ok=True)
        return p


settings = Settings()
