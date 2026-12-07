"""Application settings (env-driven, optional repo-root .env)."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[4]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=REPO_ROOT / ".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql+asyncpg://p4:p4@localhost:5432/p4"
    checkpoint_database_url: str = "postgresql://p4:p4@localhost:5432/p4"
    redis_url: str = "redis://localhost:6379/0"
    jwt_secret: str = "dev-only-change-me"
    jwt_ttl_s: int = 3600
    fernet_key: str | None = None
    embedder: Literal["fastembed", "fake"] = "fastembed"
    confidence_threshold: float = 0.80
    hmac_tolerance_s: int = 300
    langfuse_public_key: str | None = None
    langfuse_secret_key: str | None = None
    langfuse_host: str | None = None
    anthropic_model: str = "claude-sonnet-5-5"
    llm_mode: Literal["off", "replay", "live"] = "off"
    anthropic_api_key: str | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()
