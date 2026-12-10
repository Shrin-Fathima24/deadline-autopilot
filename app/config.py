"""Application settings loaded from environment variables and an optional .env file."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Validated runtime configuration for Deadline Autopilot."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Deadline Autopilot"
    environment: str = "development"
    database_url: str = "sqlite:///./deadline_autopilot.db"
    dry_run: bool = True
    mock_mode: bool = True
    llm_provider: str = "mock"
    anthropic_api_key: str | None = Field(default=None, repr=False)
    gemini_api_key: str | None = Field(default=None, repr=False)


@lru_cache
def get_settings() -> Settings:
    """Return cached settings; clear the cache in tests after changing the environment."""
    return Settings()
