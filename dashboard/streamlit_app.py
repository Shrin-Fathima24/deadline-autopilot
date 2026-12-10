"""Streamlit dashboard for runs, approvals, quarantines, audit, and metrics."""

import json
from typing import Any

import httpx
from sqlalchemy import func, select

from app.config import Settings, get_settings
from app.db import SessionLocal
from app.models import (
    Action,
    Approval,
    AuditEvent,
    EmailProcessing,
    QuarantinedEmail,
    ReviewItem,
    Run,
)
from scripts.replay_run import format_run_timeline

_TERMINAL_ACTION_STATUSES = (
    "executed",
    "failed",
    "denied",
    "invalid",
    "rate_limited",
    "execution_denied",
    "rejected",
)


def load_live_runs(limit: int = 50) -> list[dict[str, Any]]:
    """Return recent run summaries with associated action counts."""
    if limit < 1:
        raise ValueError("limit must be positive")
    with SessionLocal() as session:
        runs = list(
            session.scalars(
                select(Run).order_by(Run.started_at.desc(), Run.id.desc()).limit(limit)
            )
        )
        run_ids = [run.id for run in runs]
        action_counts = {}
        if run_ids:
            action_counts = dict(
                session.execute(
                    select(Action.run_id, func.count(Action.id))
                    .where(Action.run_id.in_(run_ids))
                    .group_by(Action.run_id)
                ).all()
            )
        return [
            {
                "id": run.id,
                "status": run.status,
                "started_at": run.started_at.isoformat(),
                "completed_at": run.completed_at.isoformat() if run.completed_at else None,
                "actions": action_counts.get(run.id, 0),
            }
            for run in runs
        ]


def load_pending_approvals(limit: int = 100) -> list[dict[str, Any]]:
    """Return pending decisions and redacted action inputs."""
    if limit < 1:
        raise ValueError("limit must be positive")
    with SessionLocal() as session:
        records = session.execute(
            select(Approval, Action)
            .join(Action, Approval.action_id == Action.id)
            .where(Approval.status == "pending")
            .order_by(Approval.requested_at, Approval.id)
            .limit(limit)
        )
        return [
            {
                "approval_id": approval.id,
                "run_id": action.run_id,
                "tool_name": action.tool_name,
                "reason": action.reason,
                "args": json.loads(action.input_json),
                "requested_at": approval.requested_at.isoformat(),
            }
            for approval, action in records
        ]


def load_quarantined_emails(limit: int = 100) -> list[dict[str, Any]]:
    """Return recent quarantine records with redacted content for dashboard display."""
    if limit < 1:
        raise ValueError("limit must be positive")
    with SessionLocal() as session:
        records = session.scalars(
            select(QuarantinedEmail)
            .order_by(QuarantinedEmail.created_at.desc(), QuarantinedEmail.id.desc())
            .limit(limit)
        )
        return [
            {
                "id": record.id,
                "message_id": record.message_id,
                "subject": record.subject,
                "status": record.status,
                "reasons": json.loads(record.reasons_json),
                "content": record.redacted_content,
                "created_at": record.created_at.isoformat(),
            }
            for record in records
        ]


def load_review_items(limit: int = 100) -> list[dict[str, Any]]:
    """Return pending clarification items with redacted content."""
    if limit < 1:
        raise ValueError("limit must be positive")
    with SessionLocal() as session:
        records = session.scalars(
            select(ReviewItem)
            .where(ReviewItem.status == "pending")
            .order_by(ReviewItem.created_at.desc(), ReviewItem.id.desc())
            .limit(limit)
        )
        return [
            {
                "id": record.id,
                "reason": record.reason,
                "content": record.redacted_content,
                "created_at": record.created_at.isoformat(),
            }
            for record in records
        ]


def load_audit_timeline(run_id: int) -> str:
    """Render a run's redacted audit events and verify the global hash chain."""
    with SessionLocal() as session:
        events = list(session.scalars(select(AuditEvent).order_by(AuditEvent.id)))
        return format_run_timeline(run_id, events)


def load_metrics(settings: Settings | None = None) -> dict[str, int | float | None]:
    """Calculate operational counts and a clearly configurable time-saved estimate."""
    active_settings = settings or get_settings()
    with SessionLocal() as session:
        emails_processed = session.scalar(
            select(func.count(EmailProcessing.id)).where(EmailProcessing.status != "processing")
        ) or 0
        actions_executed = session.scalar(
            select(func.count(Action.id)).where(Action.status == "executed")
        ) or 0
        completed_actions = session.scalar(
            select(func.count(Action.id)).where(Action.status.in_(_TERMINAL_ACTION_STATUSES))
        ) or 0
        injection_attempts_blocked = session.scalar(
            select(func.count(QuarantinedEmail.id)).where(QuarantinedEmail.status == "blocked")
        ) or 0
    success_rate = actions_executed / completed_actions if completed_actions else None
    return {
        "emails_processed": emails_processed,
        "actions_executed": actions_executed,
        "time_saved_minutes": emails_processed * active_settings.minutes_saved_per_email,
        "injection_attempts_blocked": injection_attempts_blocked,
        "completed_actions": completed_actions,
        "success_rate": success_rate,
    }


def submit_approval_decision(
    approval_id: int,
    decision: str,
    decision_note: str = "",
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Send an approval decision through the token-protected FastAPI gateway."""
    if decision not in {"approve", "reject"}:
        raise ValueError("decision must be approve or reject")
    active_settings = settings or get_settings()
    if not active_settings.approval_api_token:
        raise RuntimeError("Set APPROVAL_API_TOKEN to enable dashboard approval actions")
    url = (
        f"{active_settings.api_base_url.rstrip('/')}/approvals/"
        f"{approval_id}/{decision}"
    )
    try:
        response = httpx.post(
            url,
            headers={"X-Approval-Token": active_settings.approval_api_token},
            json={"decision_note": decision_note},
            timeout=10,
        )
    except httpx.RequestError as exc:
        raise RuntimeError(f"Could not reach the approval API: {exc}") from exc
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        try:
            detail = response.json().get("detail", "Approval request failed")
        except ValueError:
            detail = "Approval request failed"
        raise RuntimeError(f"Approval API returned {response.status_code}: {detail}") from exc
    return response.json()


def _render_live_runs(st) -> None:
    metrics = load_metrics()
    columns = st.columns(3)
    columns[0].metric("Emails processed", metrics["emails_processed"])
    columns[1].metric("Actions executed", metrics["actions_executed"])
    columns[2].metric(
        "Estimated time saved",
        f"{metrics['time_saved_minutes']} min",
    )

    st.subheader("Recent runs")
    runs = load_live_runs()
    if not runs:
        st.info("No inbox runs yet. The first scheduled poll runs after the configured interval.")
        return
    for run in runs:
        label = f"Run {run['id']} · {run['status'].replace('_', ' ').title()}"
        with st.expander(label):
            st.write(f"Started: {run['started_at']}")
            st.write(f"Completed: {run['completed_at'] or 'In progress'}")
            st.write(f"Actions: {run['actions']}")


def _render_approvals(st) -> None:
    approvals = load_pending_approvals()
    approval_enabled = bool(get_settings().approval_api_token)
    if not approval_enabled:
        st.warning("Set APPROVAL_API_TOKEN in the API and dashboard environments to enable decisions.")
    if not approvals:
        st.info("No actions are waiting for approval.")
        return
    for approval in approvals:
        with st.container(border=True):
            st.markdown(
                f"**Run {approval['run_id']} · {approval['tool_name']}**  \n"
                f"Requested {approval['requested_at']}"
            )
            st.write(approval["reason"])
            st.json(approval["args"])
            note = st.text_input(
                "Decision note (optional)",
                key=f"approval-note-{approval['approval_id']}",
            )
            approve_col, reject_col = st.columns(2)
            for column, decision in ((approve_col, "approve"), (reject_col, "reject")):
                if column.button(
                    decision.title(),
                    key=f"{decision}-approval-{approval['approval_id']}",
                    type="primary" if decision == "approve" else "secondary",
                    disabled=not approval_enabled,
                ):
                    try:
                        result = submit_approval_decision(
                            approval["approval_id"],
                            decision,
                            note,
                        )
                    except (RuntimeError, ValueError) as exc:
                        st.error(str(exc))
                    else:
                        st.session_state["approval_notice"] = (
                            f"Approval {approval['approval_id']} {result['status']}."
                        )
                        st.rerun()


def _render_quarantined_emails(st) -> None:
    review_items = load_review_items()
    st.subheader("Needs clarification")
    st.caption("Ambiguous dates and low-confidence extractions are held without guessing.")
    if review_items:
        for item in review_items:
            with st.expander(f"Review · {item['reason']}"):
                st.caption(f"Queued: {item['created_at']}")
                st.code(item["content"])
    else:
        st.info("No emails currently need clarification.")

    st.subheader("Shield quarantine")
    st.caption("Suspicious and blocked email is not passed to the planner. Content shown is PII-redacted.")
    quarantined = load_quarantined_emails()
    if not quarantined:
        st.info("No email is currently quarantined.")
        return
    for email in quarantined:
        label = f"{email['status'].upper()} · {email['subject'] or email['message_id']}"
        with st.expander(label):
            st.caption(f"Received by shield: {email['created_at']}")
            for reason in email["reasons"]:
                st.warning(reason)
            st.code(email["content"])


def _render_audit_timeline(st) -> None:
    runs = load_live_runs(limit=100)
    if not runs:
        st.info("No runs are available for replay.")
        return
    run_id = st.selectbox(
        "Select run",
        options=[run["id"] for run in runs],
        format_func=lambda value: f"Run {value}",
    )
    st.code(load_audit_timeline(run_id), language="text")


def _render_metrics(st) -> None:
    metrics = load_metrics()
    rate = metrics["success_rate"]
    columns = st.columns(5)
    columns[0].metric("Emails processed", metrics["emails_processed"])
    columns[1].metric("Actions executed", metrics["actions_executed"])
    columns[2].metric("Estimated time saved", f"{metrics['time_saved_minutes']} min")
    columns[3].metric("Injection attempts blocked", metrics["injection_attempts_blocked"])
    columns[4].metric("Action success rate", f"{rate:.0%}" if rate is not None else "N/A")
    st.caption(
        "Time saved is an estimate using MINUTES_SAVED_PER_EMAIL; success rate is "
        "executed actions divided by completed action outcomes."
    )


def main() -> None:
    """Render the five operational dashboard pages."""
    import streamlit as st

    st.set_page_config(page_title="Deadline Autopilot", layout="wide")
    st.title("Deadline Autopilot")
    st.caption("Inbox automation with human control and an auditable action trail.")
    notice = st.session_state.pop("approval_notice", None)
    if notice:
        st.success(notice)
    if st.button("Refresh data"):
        st.rerun()

    live_tab, approval_tab, quarantine_tab, audit_tab, metrics_tab = st.tabs(
        ["Live Runs", "Approvals queue", "Quarantined emails", "Audit timeline", "Metrics"]
    )
    with live_tab:
        _render_live_runs(st)
    with approval_tab:
        _render_approvals(st)
    with quarantine_tab:
        _render_quarantined_emails(st)
    with audit_tab:
        _render_audit_timeline(st)
    with metrics_tab:
        _render_metrics(st)


if __name__ == "__main__":
    main()
