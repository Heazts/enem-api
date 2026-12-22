from __future__ import annotations

from functools import lru_cache
from typing import Annotated

from pydantic import BeforeValidator, Field
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


def split_csv(value: str | list[str] | None) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, list):
        return [item.strip() for item in value if item.strip()]
    return [item.strip() for item in value.split(",") if item.strip()]


CSVList = Annotated[list[str], NoDecode, BeforeValidator(split_csv)]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "sqlite:///./data/enem.db"
    api_host: str = "0.0.0.0"
    api_port: int = Field(default=8000, ge=1, le=65535)
    cors_origins: CSVList = ["http://localhost:3000", "http://localhost:5173"]
    rate_limit_enabled: bool = False
    rate_limit_requests: int = Field(default=120, ge=1)
    rate_limit_window_seconds: int = Field(default=60, ge=1)
    api_key_enabled: bool = False

    # Binary asset storage. "local" serves from disk; "s3" targets any
    # S3-compatible endpoint (AWS S3, Cloudflare R2, MinIO).
    storage_backend: str = "local"
    assets_dir: str = "data/assets"
    assets_base_url: str = "/assets"
    s3_endpoint: str = ""
    s3_bucket: str = ""
    s3_access_key: str = ""
    s3_secret_key: str = ""
    s3_region: str = ""
    s3_public_base_url: str = ""

    # Secret used to derive API key lookup hashes. Must be set in production.
    api_key_pepper: str = "dev-only-pepper-change-me"

    # Importer politeness.
    importer_delay_seconds: float = Field(default=1.0, ge=0)
    importer_max_retries: int = Field(default=4, ge=1, le=10)


@lru_cache
def get_settings() -> Settings:
    return Settings()
