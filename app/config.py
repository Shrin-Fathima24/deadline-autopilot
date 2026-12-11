"""Application settings loaded from environment variables and an optional .env file."""

from functools import lru_cache

from pydantic import Field, field_validator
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
    poll_interval_minutes: int = Field(default=15, gt=0)
    api_base_url: str = "http://127.0.0.1:8000"
    minutes_saved_per_email: int = Field(default=5, ge=0)
    dry_run: bool = True
    mock_mode: bool = True
    llm_provider: str = "mock"
    mock_data_dir: str = "data/mock"
    agent_allowed_tools: dict[str, list[str]] = Field(default_factory=dict)
    allowed_notification_recipients: list[str] = Field(default_factory=list)
    default_notification_recipient: str | None = None
    approval_api_token: str | None = Field(default=None, repr=False, min_length=32)
    spreadsheet_id: str = ""
    sample_email_dir: str = "data/sample_emails"
    gmail_query: str = "newer_than:30d"
    email_timezone: str = "America/New_York"
    agent_retry_attempts: int = Field(default=3, gt=0)
    agent_retry_backoff_seconds: float = Field(default=0.5, ge=0)
    llm_json_retry_attempts: int = Field(default=2, gt=0)
    llm_confidence_threshold: float = Field(default=0.65, ge=0, le=1)
    tool_rate_limit_count: int = Field(default=30, gt=0)
    tool_rate_limit_window_seconds: int = Field(default=60, gt=0)
    google_oauth_client_secrets_path: str = "secrets/client_secret.json"
    google_oauth_token_path: str = "secrets/google-token.json"
    google_calendar_id: str = "primary"
    google_allowed_spreadsheet_ids: list[str] = Field(default_factory=list)
    google_processed_sheet_id: str = ""
    google_processed_sheet_range: str = "Processed!A:C"
    telegram_bot_token: str | None = Field(default=None, repr=False)
    telegram_chat_id: str | None = Field(default=None, repr=False)
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = Field(default=None, repr=False)
    notification_from_email: str | None = None
    anthropic_api_key: str | None = Field(default=None, repr=False)
    gemini_api_key: str | None = Field(default=None, repr=False)
    gemini_model: str = "gemini-2.5-flash"

    @field_validator("approval_api_token", mode="before")
    @classmethod
    def blank_approval_token_is_disabled(cls, value):
        """Treat the blank sample environment value as an unset optional token."""
        return None if value == "" else value


@lru_cache
def get_settings() -> Settings:
    """Return cached settings; clear the cache in tests after changing the environment."""
    return Settings()
