"""Typed configuration shared by the API, migrations, and future workers."""

from functools import lru_cache
from pathlib import Path

from pydantic import Field, HttpUrl, PostgresDsn, RedisDsn, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    database_url: PostgresDsn = Field(
        default="postgresql+psycopg://app:app@localhost:5432/orders", repr=False
    )
    redis_url: RedisDsn = "redis://localhost:6379/0"
    webhook_secret: SecretStr = Field(min_length=1)
    gateway_url: HttpUrl = "http://localhost:9000"
    consumer_url: HttpUrl = "http://localhost:9001"
    order_ttl_minutes: int = Field(default=15, ge=1)
    outbox_poll_interval_seconds: float = Field(default=2, gt=0, allow_inf_nan=False)
    expiry_sweep_interval_seconds: float = Field(default=60, gt=0, allow_inf_nan=False)

    @field_validator("database_url")
    @classmethod
    def require_sync_psycopg(cls, value: PostgresDsn) -> PostgresDsn:
        if value.scheme != "postgresql+psycopg":
            raise ValueError("DATABASE_URL must use postgresql+psycopg")
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
