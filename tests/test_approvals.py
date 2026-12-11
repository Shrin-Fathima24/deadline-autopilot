"""FastAPI tests for approval decisions and checkpoint-only execution."""

import hashlib
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.db import Base, ensure_approval_payload_integrity, get_db
from app.main import app
from app.models import Action, Approval, ApprovalPayload, AuditEvent, Run
from app.models import EmailProcessing, ReviewItem
from audit.recorder import verify_audit_chain
from safety.checkpoint import RateLimiter, checkpoint
from tools.registry import build_registry

APPROVAL_TOKEN = "test-approval-token-with-at-least-32-characters"


def test_existing_approval_payloads_receive_integrity_hash():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE approval_payloads "
            "(approval_id INTEGER PRIMARY KEY, agent_id VARCHAR(100) NOT NULL, args_json TEXT NOT NULL)"
        )
        connection.exec_driver_sql(
            "INSERT INTO approval_payloads VALUES (1, 'email_processor', '{\"subject\": \"Reminder\"}')"
        )

    ensure_approval_payload_integrity(engine)

    with engine.connect() as connection:
        payload_hash = connection.exec_driver_sql(
            "SELECT payload_hash FROM approval_payloads WHERE approval_id = 1"
        ).scalar_one()
    expected_hash = hashlib.sha256(b'{"subject":"Reminder"}').hexdigest()
    assert payload_hash == expected_hash
    engine.dispose()


@pytest.fixture
def approval_api(tmp_path, monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    settings = Settings(
        database_url="sqlite://",
        dry_run=True,
        mock_mode=True,
        mock_data_dir=str(tmp_path),
        spreadsheet_id="synthetic-review-sheet",
        agent_allowed_tools={
            "email_processor": [
                "send_notification",
                "create_calendar_event",
                "append_sheet_row",
                "mark_email_processed",
            ]
        },
        allowed_notification_recipients=["student@example.test"],
        approval_api_token=APPROVAL_TOKEN,
    )
    monkeypatch.setattr("app.main.get_settings", lambda: settings)

    def override_db():
        with factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    with TestClient(app) as client:
        with factory() as session:
            checkpoint(
                "email_processor",
                "send_notification",
                {
                    "channel": "email",
                    "recipient": "student@example.test",
                    "subject": "Deadline reminder",
                    "message": "Database design assignment due tomorrow",
                },
                session=session,
                settings=settings,
                registry=build_registry(settings),
                rate_limiter=RateLimiter(),
            )
            approval = session.scalar(select(Approval))
            assert approval is not None
            approval_id = approval.id
        yield client, factory, settings, approval_id, tmp_path
    app.dependency_overrides.pop(get_db, None)
    engine.dispose()


def test_pending_approvals_endpoint_redacts_action_arguments(approval_api):
    client, _, _, approval_id, _ = approval_api

    response = client.get(
        "/approvals/pending",
        headers={"X-Approval-Token": APPROVAL_TOKEN},
    )

    assert response.status_code == 200
    payload = response.json()
    assert len(payload) == 1
    assert payload[0]["approval_id"] == approval_id
    assert "student@example.test" not in json.dumps(payload)


def test_approval_endpoints_require_configured_token(approval_api):
    client, _, _, _, _ = approval_api

    response = client.get("/approvals/pending")

    assert response.status_code == 401


def test_approve_executes_only_through_checkpoint(approval_api):
    client, factory, _, approval_id, tmp_path = approval_api

    response = client.post(
        f"/approvals/{approval_id}/approve",
        json={"decision_note": "Approved for the student"},
        headers={"X-Approval-Token": APPROVAL_TOKEN},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "executed"
    notification = json.loads((tmp_path / "notifications.json").read_text())
    assert notification[0]["recipient"] == "student@example.test"
    with factory() as session:
        approval = session.get(Approval, approval_id)
        action = session.scalar(select(Action).where(Action.tool_name == "send_notification"))
        assert approval is not None and approval.status == "executed"
        assert action is not None and action.status == "executed"
        assert session.scalar(
            select(AuditEvent).where(AuditEvent.event_type == "approval.approved")
        )


def test_reject_does_not_execute_and_cannot_be_redecided(approval_api):
    client, factory, _, approval_id, tmp_path = approval_api

    response = client.post(
        f"/approvals/{approval_id}/reject",
        json={"decision_note": "Not needed"},
        headers={"X-Approval-Token": APPROVAL_TOKEN},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "rejected"
    assert not (tmp_path / "notifications.json").exists()
    with factory() as session:
        approval = session.get(Approval, approval_id)
        action = session.scalar(select(Action).where(Action.tool_name == "send_notification"))
        assert approval is not None and approval.status == "rejected"
        assert action is not None and action.status == "rejected"

    second_response = client.post(
        f"/approvals/{approval_id}/approve",
        json={},
        headers={"X-Approval-Token": APPROVAL_TOKEN},
    )
    assert second_response.status_code == 409
    assert not (tmp_path / "notifications.json").exists()


def test_tampered_approval_payload_is_denied_and_run_is_resolved(approval_api):
    client, factory, _, approval_id, tmp_path = approval_api

    with factory() as session:
        payload = session.get(ApprovalPayload, approval_id)
        assert payload is not None
        payload.args_json = payload.args_json.replace("Deadline reminder", "Tampered reminder")
        session.commit()

    response = client.post(
        f"/approvals/{approval_id}/approve",
        json={},
        headers={"X-Approval-Token": APPROVAL_TOKEN},
    )

    assert response.status_code == 502
    assert not (tmp_path / "notifications.json").exists()
    with factory() as session:
        approval = session.get(Approval, approval_id)
        action = session.scalar(select(Action).where(Action.tool_name == "send_notification"))
        run = session.get(Run, action.run_id)
        assert approval is not None and approval.status == "execution_failed"
        assert action is not None and action.status == "execution_denied"
        assert run is not None and run.status == "completed"
        assert session.scalar(
            select(AuditEvent).where(AuditEvent.event_type == "approval.execution_denied")
        )


def test_clarification_resubmission_uses_checkpoint_and_records_audit(approval_api):
    client, factory, _, _, mock_data_dir = approval_api
    with factory() as session:
        processing = EmailProcessing(
            idempotency_key="a" * 64,
            status="needs_clarification",
            category="needs_clarification",
            title="CS 240 lab report",
            course="CS 240",
            priority="medium",
            confidence=0.3,
        )
        session.add(processing)
        session.flush()
        review = ReviewItem(
            processing_id=processing.id,
            status="pending",
            reason="The original date was ambiguous.",
            redacted_content="CS 240 lab report deadline.",
        )
        session.add(review)
        session.commit()
        review_id = review.id

    response = client.post(
        f"/reviews/{review_id}/resubmit",
        json={"corrected_at": "2027-01-20T14:30:00-05:00"},
        headers={"X-Approval-Token": APPROVAL_TOKEN},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "resubmitted"
    assert len(payload["actions"]) == 3
    assert all(action["status"] == "executed" for action in payload["actions"])
    calendar = json.loads((mock_data_dir / "calendar_events.json").read_text())
    sheet = json.loads((mock_data_dir / "sheet_rows.json").read_text())
    processed = json.loads((mock_data_dir / "processed_emails.json").read_text())
    assert calendar[0]["start"] == "2027-01-20T14:30:00-05:00"
    assert sheet[0]["values"][1] == "2027-01-20T14:30:00-05:00"
    assert processed[0]["message_id"] == "a" * 64

    with factory() as session:
        review = session.get(ReviewItem, review_id)
        processing = session.scalar(
            select(EmailProcessing).where(
                EmailProcessing.idempotency_key == "a" * 64
            )
        )
        events = list(session.scalars(select(AuditEvent).order_by(AuditEvent.id)))
        assert review is not None and review.status == "resubmitted"
        assert processing is not None and processing.status == "completed"
        assert processing.date == "2027-01-20T14:30:00-05:00"
        assert verify_audit_chain(events)
        assert any(event.event_type == "review.resubmitted" for event in events)
        assert sum(
            event.event_type == "tool.checkpoint"
            and json.loads(event.details_json).get("run_id") == payload["run_id"]
            for event in events
        ) == 3

    repeated = client.post(
        f"/reviews/{review_id}/resubmit",
        json={"corrected_at": "2027-01-20T14:30:00-05:00"},
        headers={"X-Approval-Token": APPROVAL_TOKEN},
    )
    assert repeated.status_code == 409
    assert len(json.loads((mock_data_dir / "calendar_events.json").read_text())) == 1


def test_clarification_resubmission_requires_timezone_and_auth(approval_api):
    client, _, _, _, _ = approval_api

    missing_timezone = client.post(
        "/reviews/1/resubmit",
        json={"corrected_at": "2027-01-20T14:30:00"},
        headers={"X-Approval-Token": APPROVAL_TOKEN},
    )
    unauthorized = client.post(
        "/reviews/1/resubmit",
        json={"corrected_at": "2027-01-20T14:30:00-05:00"},
    )

    assert missing_timezone.status_code == 422
    assert unauthorized.status_code == 401
