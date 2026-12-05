from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables or .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = "postgresql+psycopg://postgres:postgres@db:5432/invoices"
    openrouter_api_key: str = ""
    openrouter_model: str = "baidu/ernie-5.5-flash-preview:free"
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_timeout_seconds: float = 60.0
    log_level: str = "INFO"
    amount_tolerance: float = 0.01


@lru_cache
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()
