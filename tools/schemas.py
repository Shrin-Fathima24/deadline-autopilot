"""Strict, typed arguments accepted by registered tools."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ToolArgs(BaseModel):
    """Shared policy for tool input: reject unknown fields and trim text values."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class CalendarEventArgs(ToolArgs):
    """Calendar event data with timezone-aware start and end values."""

    title: str = Field(min_length=1, max_length=200)
    start: datetime
    end: datetime
    description: str = Field(default="", max_length=4000)

    @field_validator("start", "end")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("event timestamps must include a timezone")
        return value

    @model_validator(mode="after")
    def end_after_start(self) -> "CalendarEventArgs":
        if self.end <= self.start:
            raise ValueError("event end must be after start")
        return self


class AppendSheetRowArgs(ToolArgs):
    """A row to append to a Google spreadsheet or its local mock."""

    spreadsheet_id: str = Field(min_length=1, max_length=200)
    range_name: str = Field(default="Sheet1!A:Z", min_length=1, max_length=200)
    values: list[str] = Field(min_length=1, max_length=100)


class CreateSpreadsheetArgs(ToolArgs):
    """A title for a new Google spreadsheet or local mock record."""

    title: str = Field(min_length=1, max_length=100)


class NotificationArgs(ToolArgs):
    """A notification delivered via Telegram or SMTP email."""

    channel: Literal["telegram", "email"]
    message: str = Field(min_length=1, max_length=4000)
    recipient: str | None = Field(default=None, max_length=320)
    subject: str = Field(default="Deadline Autopilot reminder", max_length=200)

    @model_validator(mode="after")
    def require_email_recipient(self) -> "NotificationArgs":
        if self.channel == "email" and not self.recipient:
            raise ValueError("recipient is required for email notifications")
        return self


class MarkEmailProcessedArgs(ToolArgs):
    """Identifier and optional subject for an application-managed processed marker."""

    message_id: str = Field(min_length=1, max_length=500)
    subject: str = Field(default="", max_length=500)
