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
        agent_allowed_tools={"email_processor": ["send_notification"]},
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
