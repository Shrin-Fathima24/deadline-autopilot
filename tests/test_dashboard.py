"""Tests for dashboard data views and approval API requests."""

import json
from pathlib import Path

from streamlit.testing.v1 import AppTest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.db import Base, engine as app_engine
from app.models import (
    Action,
    Approval,
    EmailProcessing,
    QuarantinedEmail,
    Run,
)
from audit.recorder import record_event
from dashboard.streamlit_app import (
    load_audit_timeline,
    load_live_runs,
    load_metrics,
    load_pending_approvals,
    submit_approval_decision,
)


def _dashboard_session(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr("dashboard.streamlit_app.SessionLocal", factory)
    return engine, factory


def test_dashboard_loaders_report_runs_metrics_approvals_and_audit(monkeypatch):
    engine, factory = _dashboard_session(monkeypatch)
    try:
        with factory() as session:
            run = Run(status="completed", summary="Synthetic run")
            session.add(run)
            session.flush()
            session.add_all(
                [
                    Action(run_id=run.id, tool_name="append_sheet_row", status="executed", reason="Logged"),
                    Action(run_id=run.id, tool_name="create_calendar_event", status="failed", reason="Failed"),
                    Action(run_id=run.id, tool_name="send_notification", status="denied", reason="Denied"),
                    Action(
                        run_id=run.id,
                        tool_name="send_notification",
                        status="needs_approval",
                        reason="Requires approval",
                        input_json=json.dumps({"recipient": "[EMAIL]"}),
                    ),
                ]
            )
            session.flush()
            pending_action = session.query(Action).filter_by(status="needs_approval").one()
            session.add(Approval(action_id=pending_action.id, status="pending"))
            session.add_all(
                [
                    EmailProcessing(idempotency_key="email-1", status="completed"),
                    EmailProcessing(idempotency_key="email-2", status="quarantined"),
                    EmailProcessing(idempotency_key="email-3", status="processing"),
                ]
            )
            session.add_all(
                [
                    QuarantinedEmail(message_id="blocked-1", status="blocked", redacted_content="blocked"),
                    QuarantinedEmail(message_id="suspicious-1", status="suspicious", redacted_content="suspicious"),
                ]
            )
            record_event(
                session,
                event_type="tool.executed",
                actor="agent",
                run_id=run.id,
                step="execution",
                tool="append_sheet_row",
                args={"value": "synthetic"},
                decision="executed",
                reasoning="Recorded a deadline",
                result={"status": "ok"},
                details={},
            )
            session.commit()
            run_id = run.id

        assert load_live_runs()[0]["id"] == run_id
        metrics = load_metrics(Settings(database_url="sqlite://", minutes_saved_per_email=5))
        assert metrics == {
            "emails_processed": 2,
            "actions_executed": 1,
            "time_saved_minutes": 10,
            "injection_attempts_blocked": 1,
            "completed_actions": 3,
            "success_rate": 1 / 3,
        }

        approvals = load_pending_approvals()
        assert len(approvals) == 1
        assert approvals[0]["args"] == {"recipient": "[EMAIL]"}
        timeline = load_audit_timeline(run_id)
        assert "append_sheet_row" in timeline
        assert "Recorded a deadline" in timeline
    finally:
        engine.dispose()


def test_approval_decision_uses_authenticated_api(monkeypatch):
    settings = Settings(
        database_url="sqlite://",
        api_base_url="http://localhost:9000/",
        approval_api_token="a" * 32,
    )
    seen = {}

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"status": "executed"}

    def fake_post(url, **kwargs):
        seen["url"] = url
        seen.update(kwargs)
        return Response()

    monkeypatch.setattr("dashboard.streamlit_app.httpx.post", fake_post)

    response = submit_approval_decision(12, "approve", "Reviewed", settings)

    assert response == {"status": "executed"}
    assert seen["url"] == "http://localhost:9000/approvals/12/approve"
    assert seen["headers"] == {"X-Approval-Token": "a" * 32}
    assert seen["json"] == {"decision_note": "Reviewed"}


def test_approval_decision_requires_a_valid_choice_and_token():
    settings = Settings(database_url="sqlite://")

    try:
        submit_approval_decision(1, "skip", "", settings)
    except ValueError as exc:
        assert "approve or reject" in str(exc)
    else:
        raise AssertionError("Invalid decisions must be rejected")

    try:
        submit_approval_decision(1, "approve", "", settings)
    except RuntimeError as exc:
        assert "APPROVAL_API_TOKEN" in str(exc)
    else:
        raise AssertionError("Approval calls must require a configured token")


def test_streamlit_dashboard_renders_all_five_pages():
    Base.metadata.create_all(bind=app_engine)
    app_path = Path(__file__).resolve().parents[1] / "dashboard" / "streamlit_app.py"

    app_test = AppTest.from_file(str(app_path)).run()

    assert not app_test.exception
    assert [tab.label for tab in app_test.tabs] == [
        "Live Runs",
        "Approvals queue",
        "Quarantined emails",
        "Audit timeline",
        "Metrics",
    ]
