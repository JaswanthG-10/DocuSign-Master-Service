"""Application configuration using Pydantic BaseSettings."""

from __future__ import annotations

import json
from functools import lru_cache
from typing import Annotated, Any

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

_PLACEHOLDER_PATTERNS = (
    "placeholder",
    "changeme",
    "change-me",
    "change_me",
    "your-",
    "your_",
    "replace-me",
    "replace_me",
    "secret-here",
    "example",
    "todo",
    "xxx",
)


def _is_placeholder(value: str | None) -> bool:
    """Return True if a secret value is empty or looks like a placeholder."""
    if not value or not value.strip():
        return True
    lowered = value.strip().lower()
    if lowered in {"secret", "password", "minioadmin", "admin", "test", "dev"}:
        return True
    return any(pattern in lowered for pattern in _PLACEHOLDER_PATTERNS)


class Settings(BaseSettings):
    """Centralized, environment-driven settings for DocuSign Master Service."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- App metadata ---
    APP_NAME: str = "docusign-master-service"
    APP_ENV: str = Field(default="development", description="development | staging | production")
    LOG_LEVEL: str = "INFO"
    DEBUG: bool = False
    DATA_DIR: str = "./data"
    HEARTBEAT_INTERVAL_SECONDS: float = 30.0
    CRASH_TIMEOUT_MINUTES: int = 15
    DETAIL_CHECKPOINT_BATCH_SIZE: int = 10
    AUTO_RESUME_CRASHED_ON_STARTUP: bool = False

    # --- Database ---
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/docusign_master"
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20
    DB_POOL_TIMEOUT: int = 30
    DB_ECHO: bool = False

    # --- DocuSign API & Auth ---
    DOCUSIGN_INTEGRATION_KEY: str = ""
    DOCUSIGN_USER_ID: str = ""
    DOCUSIGN_PRIVATE_KEY: str = ""
    DOCUSIGN_PRIVATE_KEY_PATH: str = ""
    DOCUSIGN_AUTH_SERVER: str = "account-d.docusign.com"
    DOCUSIGN_SCOPES: str = "signature impersonation"
    DOCUSIGN_AUTH_TIMEOUT: float = 15.0
    DOCUSIGN_REQUEST_TIMEOUT: float = 30.0
    DOCUSIGN_TOKEN_EXPIRY_BUFFER_SECONDS: int = 300

    # --- Rate limiting ---
    DOCUSIGN_MAX_RETRIES_ON_429: int = 5
    DOCUSIGN_DEFAULT_RETRY_AFTER_SECONDS: float = 60.0

    # --- Pagination ---
    DOCUSIGN_DEFAULT_PAGE_SIZE: int = 100

    # --- MinIO ---
    MINIO_ENDPOINT: str = "localhost:9000"
    MINIO_BUCKET: str = "docusign-data"
    MINIO_ACCESS_KEY: str = ""
    MINIO_SECRET_KEY: str = ""
    MINIO_SECURE: bool = False

    # --- Resilience ---
    EXTERNAL_CALL_MAX_RETRIES: int = 3
    EXTERNAL_CALL_RETRY_DELAYS: Annotated[list[float], NoDecode] = Field(
        default_factory=lambda: [1.0, 2.0, 4.0]
    )
    EXTERNAL_CALL_JITTER: float = 0.25
    DLQ_PAYLOAD_MAX_BYTES: int = 16384

    # --- HMAC Security ---
    HMAC_ENABLED: bool = True
    HMAC_SECRET_KEY_CORE: str = ""
    HMAC_SECRET_KEY_ENGINEER: str = ""
    HMAC_SIGNATURE_MAX_AGE: int = 300
    HMAC_INCLUDE_QUERY_STRING: bool = False
    HMAC_CLIENT_CONFIG: dict[str, Any] = Field(
        default_factory=lambda: {
            "coordinator-1": "coordinator",
            "coordinator": "coordinator",
            "engineer-1": "engineer",
            "engineer": "engineer",
        }
    )

    # --- Encryption ---
    ENCRYPTION_KEY: str = ""

    # --- Health check flags ---
    HEALTH_CHECK_DB: bool = True
    HEALTH_CHECK_MINIO: bool = True

    @field_validator("APP_ENV")
    @classmethod
    def normalize_app_env(cls, v: str) -> str:
        """Normalize environment name to lowercase."""
        allowed = {"development", "dev", "test", "testing", "staging", "production", "prod"}
        normalized = v.strip().lower()
        if normalized not in allowed:
            raise ValueError(f"Unsupported APP_ENV '{v}'. Must be one of {sorted(allowed)}.")
        if normalized == "dev":
            return "development"
        if normalized == "prod":
            return "production"
        return normalized

    @field_validator("LOG_LEVEL")
    @classmethod
    def normalize_log_level(cls, v: str) -> str:
        """Normalize log level to uppercase."""
        return v.strip().upper()

    @field_validator("EXTERNAL_CALL_RETRY_DELAYS", mode="before")
    @classmethod
    def parse_retry_delays(cls, v: Any) -> list[float]:
        """Accept either a list of floats, JSON array string, or comma-separated string."""
        if isinstance(v, list):
            return [float(x) for x in v]
        if isinstance(v, str):
            raw = v.strip()
            if not raw:
                return [1.0, 2.0, 4.0]
            if raw.startswith("["):
                return [float(x) for x in json.loads(raw)]
            return [float(x.strip()) for x in raw.split(",") if x.strip()]
        raise ValueError("EXTERNAL_CALL_RETRY_DELAYS must be a list or comma-separated string.")

    @field_validator("HMAC_CLIENT_CONFIG", mode="before")
    @classmethod
    def parse_hmac_client_config(cls, v: Any) -> dict[str, Any]:
        """Accept a dict or JSON object string for HMAC_CLIENT_CONFIG."""
        if v is None or v == "":
            return {}
        if isinstance(v, dict):
            return v
        if isinstance(v, str):
            parsed = json.loads(v)
            if not isinstance(parsed, dict):
                raise ValueError("HMAC_CLIENT_CONFIG must decode to a JSON object.")
            return parsed
        raise ValueError("HMAC_CLIENT_CONFIG must be a dict or JSON object string.")

    @model_validator(mode="after")
    def validate_strict_environment(self) -> Settings:
        """Validate timing invariants and fail fast in staging/production on insecure config."""
        if self.CRASH_TIMEOUT_MINUTES * 60 <= self.HEARTBEAT_INTERVAL_SECONDS:
            raise ValueError(
                "CRASH_TIMEOUT_MINUTES * 60 must be strictly greater than HEARTBEAT_INTERVAL_SECONDS."
            )
        if self.APP_ENV in {"staging", "production"}:
            errors: list[str] = []
            if self.DEBUG:
                errors.append("DEBUG must be False in staging/production.")
            if not self.HMAC_ENABLED:
                errors.append("HMAC_ENABLED must be True in staging/production.")
            if _is_placeholder(self.HMAC_SECRET_KEY_CORE):
                errors.append("HMAC_SECRET_KEY_CORE is missing or a placeholder value.")
            if _is_placeholder(self.HMAC_SECRET_KEY_ENGINEER):
                errors.append("HMAC_SECRET_KEY_ENGINEER is missing or a placeholder value.")
            if _is_placeholder(self.MINIO_ACCESS_KEY) or _is_placeholder(self.MINIO_SECRET_KEY):
                errors.append("MINIO_ACCESS_KEY and MINIO_SECRET_KEY must be non-placeholder values.")
            if "postgres:postgres@" in self.DATABASE_URL or _is_placeholder(
                self.DATABASE_URL.split("://", 1)[-1]
            ):
                errors.append("DATABASE_URL uses default or placeholder credentials.")
            if self.ENCRYPTION_KEY and _is_placeholder(self.ENCRYPTION_KEY):
                errors.append("ENCRYPTION_KEY must not be a placeholder value.")
            if errors:
                raise ValueError(
                    f"Invalid configuration for APP_ENV='{self.APP_ENV}': " + "; ".join(errors)
                )
        return self

    @property
    def is_production_like(self) -> bool:
        """Return True when running in staging or production."""
        return self.APP_ENV in {"staging", "production"}


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()


def clear_settings_cache() -> None:
    """Clear the cached Settings instance (useful for tests)."""
    get_settings.cache_clear()
