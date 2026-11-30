"""Settings, read from environment variables prefixed ``VT_`` (or a ``.env`` file)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PLACEHOLDER_KEY = "change-me"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="VT_", env_file=(".env", "../.env"), extra="ignore"
    )

    env: Literal["dev", "prod", "test"] = "dev"
    api_key: SecretStr
    database_url: str = "postgresql+asyncpg://voidtrader:voidtrader@localhost:5432/voidtrader"
    # Set to an empty string to disable Redis (e.g. tests).
    redis_url: str = "redis://localhost:6379/0"
    cors_origins: list[str] = ["http://localhost:5173", "http://localhost:8080"]

    @model_validator(mode="after")
    def _check_api_key(self) -> Settings:
        key = self.api_key.get_secret_value()
        if self.env == "prod" and (key == PLACEHOLDER_KEY or len(key) < 24):
            raise ValueError("VT_API_KEY must be set to a strong random value in prod")
        if not key:
            raise ValueError("VT_API_KEY must not be empty")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()  # api_key comes from the environment
