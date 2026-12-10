"""Smoke tests for the Phase 1 API and database models."""

from fastapi.testclient import TestClient

from app.db import Base
from app.main import app
from app.models import Action, Approval, AuditEvent, Run


def test_health_endpoint() -> None:
    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_core_database_models_are_registered() -> None:
    assert {"runs", "actions", "approvals", "audit_events"} <= set(Base.metadata.tables)
    assert Run.__tablename__ == "runs"
    assert Action.__tablename__ == "actions"
    assert Approval.__tablename__ == "approvals"
    assert AuditEvent.__tablename__ == "audit_events"
