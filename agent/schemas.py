"""Typed contracts for email classification, extraction, and tool proposals."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


EmailCategory = Literal["deadline", "event", "irrelevant", "needs_clarification"]
Priority = Literal["low", "medium", "high"]


class ToolProposal(BaseModel):
    """One typed tool request with a concise, user-facing rationale."""

    model_config = ConfigDict(extra="forbid")

    tool_name: str = Field(min_length=1, max_length=100)
    args: dict[str, object]
    reasoning: str = Field(min_length=1, max_length=500)


class EmailPlan(BaseModel):
    """Validated LLM result for one email."""

    model_config = ConfigDict(extra="forbid")

    category: EmailCategory
    title: str = Field(min_length=1, max_length=300)
    date: datetime | None = None
    course: str | None = Field(default=None, max_length=100)
    priority: Priority = "medium"
    confidence: float = Field(ge=0, le=1)
    tool_calls: list[ToolProposal] = Field(default_factory=list, max_length=10)

    @field_validator("date")
    @classmethod
    def require_timezone_for_date(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("date must include a timezone")
        return value

    @model_validator(mode="after")
    def require_date_for_actionable_notice(self) -> "EmailPlan":
        if self.category in {"deadline", "event"} and self.date is None:
            raise ValueError("actionable deadline or event must have an unambiguous date")
        if self.category == "needs_clarification" and self.tool_calls:
            raise ValueError("clarification plans must not propose tools")
        if self.category == "irrelevant" and any(
            call.tool_name != "mark_email_processed" for call in self.tool_calls
        ):
            raise ValueError("irrelevant email must not propose external actions")
        return self
