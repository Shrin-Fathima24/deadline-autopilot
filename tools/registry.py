"""Typed registry describing every available external action."""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import TypeAlias

from pydantic import BaseModel

from app.config import Settings, get_settings
from tools.backends import GoogleToolBackend, MockToolBackend
from tools.schemas import (
    AppendSheetRowArgs,
    CalendarEventArgs,
    CreateSpreadsheetArgs,
    MarkEmailProcessedArgs,
    NotificationArgs,
)


class RiskLevel(StrEnum):
    """Risk classification used by the checkpoint approval policy."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


ToolInput: TypeAlias = (
    CalendarEventArgs
    | AppendSheetRowArgs
    | CreateSpreadsheetArgs
    | NotificationArgs
    | MarkEmailProcessedArgs
)
ToolImplementation: TypeAlias = Callable[[BaseModel], dict[str, object]]


@dataclass(frozen=True)
class ToolDefinition:
    """Schema, risk level, and executor for a named tool."""

    name: str
    input_schema: type[BaseModel]
    risk_level: RiskLevel
    implementation: ToolImplementation


class ToolRegistry:
    """Immutable-by-convention lookup for declared tool definitions."""

    def __init__(self, tools: list[ToolDefinition]) -> None:
        self._tools = {tool.name: tool for tool in tools}
        if len(self._tools) != len(tools):
            raise ValueError("Tool names must be unique")

    def get(self, name: str) -> ToolDefinition | None:
        """Return a registered tool, or None when the name is unknown."""
        return self._tools.get(name)

    def names(self) -> tuple[str, ...]:
        """List registered tool names."""
        return tuple(self._tools)


def build_registry(settings: Settings | None = None) -> ToolRegistry:
    """Build tool definitions with mock backends by default, or Google/live backends."""
    settings = settings or get_settings()
    backend = (
        MockToolBackend(settings.mock_data_dir)
        if settings.mock_mode or settings.dry_run
        else GoogleToolBackend(settings)
    )
    return ToolRegistry(
        [
            ToolDefinition(
                "create_calendar_event",
                CalendarEventArgs,
                RiskLevel.MEDIUM,
                backend.create_calendar_event,
            ),
            ToolDefinition(
                "append_sheet_row",
                AppendSheetRowArgs,
                RiskLevel.MEDIUM,
                backend.append_sheet_row,
            ),
            ToolDefinition(
                "create_spreadsheet",
                CreateSpreadsheetArgs,
                RiskLevel.MEDIUM,
                backend.create_spreadsheet,
            ),
            ToolDefinition(
                "send_notification",
                NotificationArgs,
                RiskLevel.HIGH,
                backend.send_notification,
            ),
            ToolDefinition(
                "mark_email_processed",
                MarkEmailProcessedArgs,
                RiskLevel.LOW,
                backend.mark_email_processed,
            ),
        ]
    )
