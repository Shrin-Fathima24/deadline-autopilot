"""Tests for configurable inbox polling and application scheduler lifecycle."""

from fastapi.testclient import TestClient

from agent.loop import AgentRunSummary
from app.config import Settings
from app.main import app
from app.scheduler import create_inbox_scheduler, poll_inbox


def test_blank_approval_token_is_treated_as_unconfigured():
    settings = Settings(database_url="sqlite://", approval_api_token="")

    assert settings.approval_api_token is None


def test_scheduler_uses_configured_interval_and_single_instance():
    settings = Settings(database_url="sqlite://", poll_interval_minutes=7)

    scheduler = create_inbox_scheduler(settings)
    job = scheduler.get_job("inbox-poll")

    assert job is not None
    assert job.trigger.interval.total_seconds() == 7 * 60
    assert job.max_instances == 1
    assert job.coalesce is True


def test_poll_inbox_invokes_agent_once(monkeypatch):
    settings = Settings(database_url="sqlite://")
    called = []
    summary = AgentRunSummary(run_id=1)
    monkeypatch.setattr("app.scheduler.run_agent", lambda *, settings: called.append(settings) or summary)

    result = poll_inbox(settings)

    assert result is summary
    assert called == [settings]


def test_application_lifespan_starts_and_stops_scheduler(monkeypatch):
    monkeypatch.setattr("app.main.get_settings", lambda: Settings(database_url="sqlite://"))

    with TestClient(app):
        scheduler = app.state.inbox_scheduler
        assert scheduler.running
        assert scheduler.get_job("inbox-poll") is not None

    assert not scheduler.running
