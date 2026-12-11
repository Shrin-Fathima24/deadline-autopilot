"""Tests for tool permissions, approvals, rate limits, and mock execution."""

import json

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.db import Base
from app.models import Action, Approval, AuditEvent, Run
from safety.checkpoint import RateLimiter, checkpoint
from tools.registry import RiskLevel, build_registry


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _settings(tmp_path, allowed_tools, allowed_recipients=None):
    return Settings(
        database_url="sqlite://",
        dry_run=True,
        mock_mode=True,
        mock_data_dir=str(tmp_path),
        agent_allowed_tools=allowed_tools,
        allowed_notification_recipients=allowed_recipients or [],
    )


def test_allowed_tool_is_validated_executed_and_recorded(db_session, tmp_path):
    settings = _settings(tmp_path, {"email_processor": ["append_sheet_row"]})
    registry = build_registry(settings)

    result = checkpoint(
        "email_processor",
        "append_sheet_row",
        {"spreadsheet_id": "demo-sheet", "values": ["CS 210", "2027-01-18"]},
        session=db_session,
        settings=settings,
        registry=registry,
        rate_limiter=RateLimiter(),
    )

    assert result["status"] == "executed"
    stored = json.loads((tmp_path / "sheet_rows.json").read_text(encoding="utf-8"))
    assert stored[0]["values"] == ["CS 210", "2027-01-18"]
    action = db_session.scalar(select(Action))
    assert action is not None
    assert action.status == "executed"
    assert db_session.scalar(select(Run)) is not None
    assert db_session.scalar(select(AuditEvent)) is not None


def test_registry_has_typed_tools_and_processed_marker_uses_mock_json(db_session, tmp_path):
    settings = _settings(tmp_path, {"email_processor": ["mark_email_processed"]})
    registry = build_registry(settings)

    assert set(registry.names()) == {
        "create_calendar_event",
        "append_sheet_row",
        "create_spreadsheet",
        "send_notification",
        "mark_email_processed",
    }
    assert registry.get("send_notification").risk_level == RiskLevel.HIGH
    result = checkpoint(
        "email_processor",
        "mark_email_processed",
        {"message_id": "<synthetic@example.test>", "subject": "Lab report"},
        session=db_session,
        settings=settings,
        registry=registry,
        rate_limiter=RateLimiter(),
    )

    assert result["status"] == "executed"
    stored = json.loads((tmp_path / "processed_emails.json").read_text(encoding="utf-8"))
    assert stored[0]["message_id"] == "<synthetic@example.test>"
    assert stored[0]["processed_at"]


def test_spreadsheet_creation_is_checkpointed_and_mocked(db_session, tmp_path):
    settings = _settings(tmp_path, {"demo_setup": ["create_spreadsheet"]})
    result = checkpoint(
        "demo_setup",
        "create_spreadsheet",
        {"title": "Deadline Autopilot Demo (Synthetic)"},
        session=db_session,
        settings=settings,
        registry=build_registry(settings),
        rate_limiter=RateLimiter(),
    )

    assert result["status"] == "executed"
    created = json.loads((tmp_path / "spreadsheets.json").read_text(encoding="utf-8"))
    assert created[0]["title"] == "Deadline Autopilot Demo (Synthetic)"
    assert created[0]["spreadsheet_id"].startswith("mock-")
    action = db_session.scalar(select(Action))
    assert action is not None
    assert action.tool_name == "create_spreadsheet"
    assert action.status == "executed"
    assert db_session.scalar(select(AuditEvent)) is not None


def test_disallowed_tool_is_denied_and_never_executed(db_session, tmp_path):
    settings = _settings(tmp_path, {"email_processor": ["append_sheet_row"]})

    result = checkpoint(
        "email_processor",
        "create_calendar_event",
        {
            "title": "Assignment",
            "start": "2027-01-18T23:00:00-05:00",
            "end": "2027-01-19T00:00:00-05:00",
        },
        session=db_session,
        settings=settings,
        registry=build_registry(settings),
        rate_limiter=RateLimiter(),
    )

    assert result["status"] == "denied"
    assert not list(tmp_path.glob("*.json"))
    action = db_session.scalar(select(Action))
    assert action is not None
    assert action.status == "denied"
    assert db_session.scalar(select(AuditEvent)) is not None


def test_high_risk_tool_creates_pending_approval_without_execution(db_session, tmp_path):
    settings = _settings(
        tmp_path,
        {"email_processor": ["send_notification"]},
        ["student@example.test"],
    )

    result = checkpoint(
        "email_processor",
        "send_notification",
        {"channel": "email", "recipient": "student@example.test", "message": "Deadline tomorrow"},
        session=db_session,
        settings=settings,
        registry=build_registry(settings),
        rate_limiter=RateLimiter(),
    )

    assert result["status"] == "needs_approval"
    assert result["approval_id"] is not None
    approval = db_session.scalar(select(Approval))
    assert approval is not None
    assert approval.status == "pending"
    action = db_session.scalar(select(Action))
    assert action is not None
    assert action.status == "needs_approval"
    assert not list(tmp_path.glob("*.json"))


def test_notification_recipient_not_on_allowlist_is_denied(db_session, tmp_path):
    settings = _settings(tmp_path, {"email_processor": ["send_notification"]})

    result = checkpoint(
        "email_processor",
        "send_notification",
        {"channel": "email", "recipient": "outside@example.test", "message": "Deadline tomorrow"},
        session=db_session,
        settings=settings,
        registry=build_registry(settings),
        rate_limiter=RateLimiter(),
    )

    assert result["status"] == "denied"
    assert "recipient" in result["reason"].lower()
    assert db_session.scalar(select(Action).where(Action.status == "denied")) is not None
    assert db_session.scalar(select(Approval)) is None


def test_invalid_tool_arguments_are_logged_and_rejected(db_session, tmp_path):
    settings = _settings(tmp_path, {"email_processor": ["append_sheet_row"]})

    with pytest.raises(ValueError, match="invalid arguments"):
        checkpoint(
            "email_processor",
            "append_sheet_row",
            {"spreadsheet_id": "", "values": ["row"]},
            session=db_session,
            settings=settings,
            registry=build_registry(settings),
            rate_limiter=RateLimiter(),
        )

    action = db_session.scalar(select(Action))
    assert action is not None
    assert action.status == "invalid"
    assert db_session.scalar(select(AuditEvent)) is not None


def test_rate_limited_tool_is_denied_and_logged(db_session, tmp_path):
    settings = _settings(tmp_path, {"email_processor": ["append_sheet_row"]})
    limiter = RateLimiter(limit=1, window_seconds=60)
    registry = build_registry(settings)
    args = {"spreadsheet_id": "demo-sheet", "values": ["row"]}

    first = checkpoint(
        "email_processor", "append_sheet_row", args,
        session=db_session, settings=settings, registry=registry, rate_limiter=limiter,
    )
    second = checkpoint(
        "email_processor", "append_sheet_row", args,
        session=db_session, settings=settings, registry=registry, rate_limiter=limiter,
    )

    assert first["status"] == "executed"
    assert second["status"] == "denied"
    assert db_session.scalar(select(Action).where(Action.status == "rate_limited")) is not None
