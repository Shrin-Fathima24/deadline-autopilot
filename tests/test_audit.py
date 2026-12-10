"""Tamper-evident audit-chain and timeline tests."""

import json

import pytest
from sqlalchemy import create_engine, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db import Base
from app.models import AuditEvent
from audit.recorder import record_event, verify_audit_chain
from scripts.replay_run import format_run_timeline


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


def test_events_are_pii_redacted_and_hash_chained(db_session):
    first = record_event(
        db_session,
        event_type="tool.checkpoint",
        actor="email_processor",
        run_id=42,
        step="execute",
        tool="send_notification",
        args={"recipient": "student@example.test", "message": "deadline"},
        decision="approved",
        reasoning="Send the approved reminder",
        result={"status": "sent"},
        details={"action_id": 7},
    )
    second = record_event(
        db_session,
        event_type="tool.executed",
        actor="email_processor",
        run_id=42,
        step="result",
        tool="send_notification",
        args={"recipient": "student@example.test"},
        decision="executed",
        reasoning="Send the approved reminder",
        result={"status": "sent"},
        details={"action_id": 7},
    )
    db_session.commit()

    first_data = json.loads(first.details_json)
    second_data = json.loads(second.details_json)
    assert first_data["run_id"] == 42
    assert first_data["tool"] == "send_notification"
    assert first_data["decision"] == "approved"
    assert "student@example.test" not in first.details_json
    assert first_data["event_hash"]
    assert second_data["previous_hash"] == first_data["event_hash"]
    assert verify_audit_chain([first, second])

    second.details_json = second.details_json.replace("send_notification", "send_mail")
    assert not verify_audit_chain([first, second])


def test_audit_events_cannot_be_updated_or_deleted(db_session):
    event = record_event(
        db_session,
        event_type="agent.step",
        actor="agent",
        details={"status": "started"},
    )
    db_session.commit()

    with pytest.raises(IntegrityError, match="append-only"):
        db_session.execute(
            update(AuditEvent)
            .where(AuditEvent.id == event.id)
            .values(actor="tampered")
        )
        db_session.commit()
    db_session.rollback()


def test_replay_timeline_includes_run_actions_and_decisions(db_session):
    record_event(
        db_session,
        event_type="tool.approval_requested",
        actor="email_processor",
        run_id=12,
        step="approval",
        tool="send_notification",
        args={"recipient": "user@example.test"},
        decision="pending",
        reasoning="External notification requires approval",
        details={"approval_id": 5},
    )
    record_event(
        db_session,
        event_type="tool.executed",
        actor="email_processor",
        run_id=12,
        step="execution",
        tool="send_notification",
        args={"recipient": "user@example.test"},
        decision="approved",
        reasoning="Human approved the reminder",
        result={"status": "sent"},
        details={"approval_id": 5},
    )
    db_session.commit()
    events = list(db_session.scalars(select(AuditEvent).order_by(AuditEvent.id)))

    timeline = format_run_timeline(12, events)

    assert "Run 12" in timeline
    assert "send_notification" in timeline
    assert "pending" in timeline
    assert "Human approved the reminder" in timeline
    assert "user@example.test" not in timeline
