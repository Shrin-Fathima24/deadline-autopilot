"""APScheduler integration for periodic inbox processing."""

import logging

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from agent.loop import AgentRunSummary, run_agent
from app.config import Settings, get_settings

logger = logging.getLogger(__name__)


def poll_inbox(settings: Settings | None = None) -> AgentRunSummary:
    """Run one inbox poll; failures propagate to APScheduler after agent audit logging."""
    active_settings = settings or get_settings()
    summary = run_agent(settings=active_settings)
    logger.info(
        "Inbox poll completed: run_id=%s fetched=%s processed=%s actions=%s approvals=%s",
        summary.run_id,
        summary.fetched,
        summary.processed,
        summary.actions_executed,
        summary.approvals_requested,
    )
    return summary


def create_inbox_scheduler(settings: Settings | None = None) -> BackgroundScheduler:
    """Create a single-instance, coalescing interval job without starting its thread."""
    active_settings = settings or get_settings()
    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(
        poll_inbox,
        trigger=IntervalTrigger(minutes=active_settings.poll_interval_minutes),
        id="inbox-poll",
        args=(active_settings,),
        max_instances=1,
        coalesce=True,
        misfire_grace_time=60,
        replace_existing=True,
    )
    return scheduler
