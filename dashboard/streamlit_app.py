"""Streamlit dashboard for runs, approvals, quarantines, audit, and metrics."""

import html
import json
from datetime import date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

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
from audit.recorder import verify_audit_chain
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

_CUSTOM_CSS = """
<style>
.block-container { padding-top: 1.7rem; padding-bottom: 2.5rem; }
[data-testid="stMetric"] {
    background: linear-gradient(145deg, rgba(33, 42, 56, .88), rgba(24, 31, 43, .92));
    border: 1px solid rgba(148, 163, 184, .16);
    border-radius: 16px;
    padding: 1rem 1.1rem;
    box-shadow: 0 8px 24px rgba(0, 0, 0, .16);
}
.status-badge {
    display: inline-block;
    padding: .25rem .65rem;
    border-radius: 999px;
    font-size: .78rem;
    font-weight: 700;
    letter-spacing: .01em;
}
.status-success { color: #7ee2b8; background: rgba(46, 160, 113, .16); }
.status-pending { color: #ffc96b; background: rgba(217, 153, 34, .18); }
.status-danger { color: #ff8e8e; background: rgba(248, 81, 73, .16); }
.status-neutral { color: #b7c3d0; background: rgba(148, 163, 184, .14); }
.brand-mark {
    display: flex;
    align-items: center;
    gap: .75rem;
    padding: .5rem 0 1.25rem;
}
.brand-emoji { font-size: 2rem; }
.brand-name { font-size: 1.12rem; font-weight: 750; line-height: 1.15; }
.brand-subtitle { color: #99a8b8; font-size: .78rem; margin-top: .2rem; }
.warning-card {
    border: 1px solid rgba(248, 81, 73, .35);
    border-left: 4px solid #f85149;
    background: rgba(248, 81, 73, .08);
    border-radius: 14px;
    padding: 1rem 1.1rem;
    margin: .65rem 0;
}
.timeline-item {
    position: relative;
    border-left: 2px solid rgba(86, 196, 177, .42);
    margin-left: .5rem;
    padding: 0 0 1.1rem 1.3rem;
}
.timeline-item:last-child { border-left-color: transparent; padding-bottom: 0; }
.timeline-dot {
    position: absolute;
    left: -.42rem;
    top: .18rem;
    width: .68rem;
    height: .68rem;
    border-radius: 50%;
    background: #48c9b0;
    box-shadow: 0 0 0 4px rgba(72, 201, 176, .12);
}
.timeline-heading { font-weight: 700; }
.timeline-meta { color: #9aa8b7; font-size: .82rem; margin-top: .18rem; }
.timeline-reason { margin-top: .45rem; color: #d3dbe4; }
</style>
"""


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
    """Return pending decisions with redacted action and matching extraction details."""
    if limit < 1:
        raise ValueError("limit must be positive")
    with SessionLocal() as session:
        records = list(
            session.execute(
                select(Approval, Action)
                .join(Action, Approval.action_id == Action.id)
                .where(Approval.status == "pending")
                .order_by(Approval.requested_at, Approval.id)
                .limit(limit)
            )
        )
        plans = [
            json.loads(result_json)
            for result_json in session.scalars(
                select(EmailProcessing.result_json).where(EmailProcessing.result_json.is_not(None))
            )
        ]
        approvals = []
        for approval, action in records:
            args = json.loads(action.input_json)
            context = _approval_context(action.tool_name, args, plans)
            approvals.append(
                {
                "approval_id": approval.id,
                "run_id": action.run_id,
                "tool_name": action.tool_name,
                "reason": action.reason,
                "reasoning": action.reason,
                "args": args,
                **context,
                "requested_at": approval.requested_at.isoformat(),
                }
            )
        return approvals


def _approval_context(
    tool_name: str,
    action_args: dict[str, Any],
    plans: list[dict[str, Any]],
) -> dict[str, Any]:
    """Match a pending action to its stored, redacted extraction without changing execution."""
    normalized_args = json.dumps(action_args, sort_keys=True, separators=(",", ":"), default=str)
    for plan in plans:
        for proposal in plan.get("tool_calls", []):
            proposal_args = proposal.get("args", {})
            normalized_proposal = json.dumps(
                proposal_args,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            )
            if proposal.get("tool_name") != tool_name or normalized_proposal != normalized_args:
                continue
            processed_call = next(
                (
                    call.get("args", {})
                    for call in plan.get("tool_calls", [])
                    if call.get("tool_name") == "mark_email_processed"
                ),
                {},
            )
            return {
                "email_subject": processed_call.get("subject")
                or action_args.get("subject")
                or plan.get("title")
                or "Related notice",
                "extracted_fields": {
                    field: plan.get(field)
                    for field in ("category", "title", "date", "course", "priority")
                    if plan.get(field) is not None
                },
                "confidence": plan.get("confidence"),
            }
    return {
        "email_subject": action_args.get("subject") or action_args.get("title") or "Related notice",
        "extracted_fields": {},
        "confidence": None,
    }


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
        records = session.execute(
            select(ReviewItem, EmailProcessing)
            .join(EmailProcessing, ReviewItem.processing_id == EmailProcessing.id)
            .where(ReviewItem.status == "pending")
            .order_by(ReviewItem.created_at.desc(), ReviewItem.id.desc())
            .limit(limit)
        )
        items = []
        for review, processing in records:
            extracted_fields = {
                field: getattr(processing, field)
                for field in ("category", "title", "date", "course", "priority")
                if getattr(processing, field) is not None
            }
            items.append(
                {
                    "id": review.id,
                    "reason": review.reason,
                    "content": review.redacted_content,
                    "created_at": review.created_at.isoformat(),
                    "extracted_fields": extracted_fields,
                    "confidence": processing.confidence,
                }
            )
        return items


def load_audit_timeline(run_id: int) -> str:
    """Render a run's redacted audit events and verify the global hash chain."""
    with SessionLocal() as session:
        events = list(session.scalars(select(AuditEvent).order_by(AuditEvent.id)))
        return format_run_timeline(run_id, events)


def load_audit_events(run_id: int) -> tuple[bool, list[dict[str, Any]]]:
    """Return one run's redacted timeline and global hash-chain verification status."""
    with SessionLocal() as session:
        all_events = list(session.scalars(select(AuditEvent).order_by(AuditEvent.id)))
    run_events = []
    for event in all_events:
        payload = json.loads(event.details_json)
        if payload.get("run_id") != run_id:
            continue
        run_events.append(
            {
                "timestamp": payload.get("timestamp", event.created_at.isoformat()),
                "step": payload.get("step") or event.event_type,
                "tool": payload.get("tool"),
                "reasoning": payload.get("reasoning"),
                "decision": payload.get("decision"),
                "event_type": event.event_type,
            }
        )
    return verify_audit_chain(all_events), run_events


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


def load_actions_per_day(days: int = 14) -> list[dict[str, Any]]:
    """Return daily action counts for the most recent days containing activity."""
    if days < 1:
        raise ValueError("days must be positive")
    with SessionLocal() as session:
        rows = session.execute(
            select(func.date(Action.created_at), func.count(Action.id))
            .group_by(func.date(Action.created_at))
            .order_by(func.date(Action.created_at).desc())
            .limit(days)
        ).all()
    return [{"day": str(day), "actions": count} for day, count in reversed(rows)]


def load_classification_breakdown() -> dict[str, int]:
    """Return email counts grouped by their stored classification."""
    with SessionLocal() as session:
        rows = session.execute(
            select(EmailProcessing.category, func.count(EmailProcessing.id))
            .where(EmailProcessing.category.is_not(None))
            .group_by(EmailProcessing.category)
            .order_by(EmailProcessing.category)
        ).all()
    return {str(category): count for category, count in rows}


def load_time_comparison(settings: Settings | None = None) -> dict[str, float]:
    """Compare configured manual minutes with recorded completed-run duration."""
    active_settings = settings or get_settings()
    metrics = load_metrics(active_settings)
    with SessionLocal() as session:
        runs = session.execute(
            select(Run.started_at, Run.completed_at).where(Run.completed_at.is_not(None))
        ).all()
    elapsed_seconds = sum(
        max(0.0, (completed_at - started_at).total_seconds())
        for started_at, completed_at in runs
    )
    return {
        "manual_minutes": float(metrics["time_saved_minutes"] or 0),
        "agent_minutes": round(elapsed_seconds / 60, 2),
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


def submit_review_resubmission(
    review_id: int,
    corrected_at: datetime,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Send a corrected date and time through the token-protected FastAPI gateway."""
    if corrected_at.tzinfo is None or corrected_at.utcoffset() is None:
        raise ValueError("Corrected date and time must include a timezone")
    active_settings = settings or get_settings()
    if not active_settings.approval_api_token:
        raise RuntimeError("Set APPROVAL_API_TOKEN to enable clarification resubmission")
    url = (
        f"{active_settings.api_base_url.rstrip('/')}/reviews/"
        f"{review_id}/resubmit"
    )
    try:
        response = httpx.post(
            url,
            headers={"X-Approval-Token": active_settings.approval_api_token},
            json={"corrected_at": corrected_at.isoformat()},
            timeout=10,
        )
    except httpx.RequestError as exc:
        raise RuntimeError(f"Could not reach the clarification API: {exc}") from exc
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        try:
            detail = response.json().get("detail", "Clarification resubmission failed")
        except ValueError:
            detail = "Clarification resubmission failed"
        raise RuntimeError(
            f"Clarification API returned {response.status_code}: {detail}"
        ) from exc
    return response.json()


def _status_badge(status: str, label: str | None = None) -> str:
    """Create a safely escaped colored status badge."""
    normalized = status.casefold()
    if normalized in {"completed", "executed", "approved"}:
        style = "success"
        display = label or "Completed"
    elif normalized in {"pending", "needs_approval", "awaiting_approval", "suspicious"}:
        style = "pending"
        display = label or "Pending approval"
    elif normalized in {"quarantined", "blocked", "failed", "dead_letter"}:
        style = "danger"
        display = label or ("Quarantined" if normalized == "quarantined" else "Blocked")
    else:
        style = "neutral"
        display = label or status.replace("_", " ").title()
    return (
        f'<span class="status-badge status-{style}">'
        f"{html.escape(display)}</span>"
    )


def _render_metric_cards(st, metrics: dict[str, int | float | None]) -> None:
    rate = metrics["success_rate"]
    values = (
        ("📨 Emails processed", metrics["emails_processed"]),
        ("⚡ Actions executed", metrics["actions_executed"]),
        ("⏱️ Time saved", f"{metrics['time_saved_minutes']} min"),
        ("🛡️ Injections blocked", metrics["injection_attempts_blocked"]),
        ("✅ Success rate", f"{rate:.0%}" if rate is not None else "N/A"),
    )
    columns = st.columns(5)
    for column, (label, value) in zip(columns, values):
        column.metric(label, value)


def _render_action_chart(st) -> None:
    import pandas as pd

    st.subheader("Actions per day")
    rows = load_actions_per_day()
    if not rows:
        st.info("Action activity will appear here after the first run.")
        return
    data = pd.DataFrame(rows).set_index("day")
    st.bar_chart(data, y="actions", color="#48c9b0", use_container_width=True)


def _render_classification_chart(st) -> None:
    st.subheader("Email classification")
    breakdown = load_classification_breakdown()
    if not breakdown:
        st.info("Classification data will appear here after the first run.")
        return
    values = [
        {"category": category.replace("_", " ").title(), "emails": count}
        for category, count in breakdown.items()
    ]
    st.vega_lite_chart(
        {
            "data": {"values": values},
            "mark": {"type": "arc", "innerRadius": 58},
            "encoding": {
                "theta": {"field": "emails", "type": "quantitative"},
                "color": {
                    "field": "category",
                    "type": "nominal",
                    "scale": {
                        "range": ["#48c9b0", "#f6bd60", "#8da2b8", "#f28482"]
                    },
                },
                "tooltip": [
                    {"field": "category", "type": "nominal"},
                    {"field": "emails", "type": "quantitative"},
                ],
            },
        },
        use_container_width=True,
    )


def _render_time_comparison(st) -> None:
    import pandas as pd

    st.subheader("Manual estimate vs agent runtime")
    comparison = load_time_comparison()
    data = pd.DataFrame(
        [
            {"stage": "Manual estimate", "minutes": comparison["manual_minutes"]},
            {"stage": "Agent runtime", "minutes": comparison["agent_minutes"]},
        ]
    ).set_index("stage")
    st.bar_chart(data, y="minutes", color="#7aa2f7", use_container_width=True)
    st.caption(
        "Manual time uses MINUTES_SAVED_PER_EMAIL; agent time sums recorded run durations "
        "and excludes human approval wait."
    )


def _render_live_runs(st) -> None:
    st.title("Overview")
    st.caption("A clear view of inbox processing, safety decisions, and actions.")
    _render_metric_cards(st, load_metrics())
    left, right = st.columns(2)
    with left:
        _render_action_chart(st)
    with right:
        _render_classification_chart(st)

    st.subheader("Recent runs")
    runs = load_live_runs()
    if not runs:
        st.info("No inbox runs yet. The first scheduled poll runs after the configured interval.")
        return
    for run in runs:
        with st.container(border=True):
            heading, badge = st.columns([4, 1])
            heading.markdown(f"**Run {run['id']}**")
            badge.markdown(
                _status_badge(run["status"]),
                unsafe_allow_html=True,
            )
            st.caption(
                f"Started {run['started_at']} · "
                f"{'Completed ' + run['completed_at'] if run['completed_at'] else 'Still running'}"
                f" · {run['actions']} actions"
            )


def _render_approvals(st) -> None:
    approvals = load_pending_approvals()
    review_items = load_review_items()
    approval_enabled = bool(get_settings().approval_api_token)
    st.subheader("Action approvals")
    if not approval_enabled:
        st.warning("Set APPROVAL_API_TOKEN in the API and dashboard environments to enable decisions.")
    if not approvals:
        st.info("No actions are waiting for approval.")
    for approval in approvals:
        with st.container(border=True):
            st.markdown(
                _status_badge("pending", "Pending approval"),
                unsafe_allow_html=True,
            )
            st.markdown(f"### {html.escape(approval['email_subject'])}")
            st.caption(
                f"Run {approval['run_id']} · {approval['tool_name']} · "
                f"Requested {approval['requested_at']}"
            )
            fields = approval["extracted_fields"]
            if fields:
                details = st.columns(4)
                for column, key in zip(details, ("title", "date", "course", "priority")):
                    column.caption(key.replace("_", " ").title())
                    column.write(fields.get(key) or "—")
                st.caption(
                    f"Classification: {fields.get('category', '—')} · "
                    f"Confidence: "
                    f"{approval['confidence']:.0%}"
                    if approval["confidence"] is not None
                    else f"Classification: {fields.get('category', '—')} · Confidence: unavailable"
                )
            else:
                st.caption("Extracted fields are not available for this approval.")
            st.markdown("**Reasoning**")
            st.write(approval["reasoning"])
            with st.expander("Redacted action details"):
                st.json(approval["args"])
            note = st.text_input(
                "Decision note (optional)",
                key=f"approval-note-{approval['approval_id']}",
            )
            approve_col, reject_col = st.columns(2)
            for column, decision in ((approve_col, "approve"), (reject_col, "reject")):
                if column.button(
                    "✓  Approve" if decision == "approve" else "✕  Reject",
                    key=f"{decision}-approval-{approval['approval_id']}",
                    type="primary" if decision == "approve" else "secondary",
                    disabled=not approval_enabled,
                    use_container_width=True,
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

    st.subheader("Needs clarification")
    st.caption(
        "Ambiguous dates and low-confidence extractions are held here without guessing "
        "or generating actions."
    )
    if not review_items:
        st.info("No emails currently need clarification.")
    for item in review_items:
        fields = item["extracted_fields"]
        with st.container(border=True):
            st.markdown(
                _status_badge("pending", "Needs clarification"),
                unsafe_allow_html=True,
            )
            st.markdown(f"### {html.escape(fields.get('title') or 'Email needs clarification')}")
            if fields:
                details = st.columns(4)
                for column, key in zip(details, ("title", "date", "course", "priority")):
                    column.caption(key.replace("_", " ").title())
                    column.write(fields.get(key) or "—")
            confidence = item["confidence"]
            st.caption(
                f"Confidence: {confidence:.0%}" if confidence is not None else "Confidence: unavailable"
            )
            st.markdown("**Why it needs review**")
            st.write(item["reason"])
            with st.expander("View redacted email"):
                st.code(item["content"])
            with st.form(f"resubmit-review-{item['id']}"):
                date_column, time_column = st.columns(2)
                corrected_date = date_column.date_input(
                    "Corrected date",
                    value=date.today(),
                    key=f"review-date-{item['id']}",
                )
                corrected_time = time_column.time_input(
                    "Corrected time",
                    value=time(9, 0),
                    key=f"review-time-{item['id']}",
                )
                submitted = st.form_submit_button(
                    "Resubmit corrected date and time",
                    type="primary",
                    use_container_width=True,
                    disabled=not approval_enabled,
                )
            if submitted:
                timezone = ZoneInfo(get_settings().email_timezone)
                corrected_at = datetime.combine(
                    corrected_date,
                    corrected_time,
                    tzinfo=timezone,
                )
                try:
                    result = submit_review_resubmission(item["id"], corrected_at)
                except (RuntimeError, ValueError) as exc:
                    st.error(str(exc))
                else:
                    st.session_state["review_notice"] = (
                        f"Clarification {item['id']} resubmitted; "
                        f"{len(result['actions'])} actions executed."
                    )
                    st.rerun()

def _render_quarantined_emails(st) -> None:
    st.title("Quarantined emails")
    st.subheader("Shield quarantine")
    st.caption("Suspicious and blocked email is not passed to the planner. Content shown is PII-redacted.")
    quarantined = load_quarantined_emails()
    if not quarantined:
        st.info("No email is currently quarantined.")
        return
    for email in quarantined:
        subject = email["subject"] or email["message_id"]
        with st.container(border=True):
            st.markdown(
                '<div class="warning-card">'
                f'<div>{_status_badge(email["status"], email["status"].title())}</div>'
                f"<strong>{html.escape(subject)}</strong>"
                "</div>",
                unsafe_allow_html=True,
            )
            st.caption(f"Received by shield: {email['created_at']}")
            for reason in email["reasons"]:
                st.warning(reason)
            with st.expander("View redacted email content"):
                st.code(email["content"])


def _render_audit_timeline(st) -> None:
    st.title("Audit timeline")
    runs = load_live_runs(limit=100)
    if not runs:
        st.info("No runs are available for replay.")
        return
    runs_with_actions = [run for run in runs if run["actions"] > 0]
    selectable_runs = runs_with_actions or runs
    run_id = st.selectbox(
        "Select run",
        options=[run["id"] for run in selectable_runs],
        format_func=lambda value: f"Run {value}",
    )
    chain_valid, events = load_audit_events(run_id)
    st.markdown(
        _status_badge(
            "completed" if chain_valid else "blocked",
            "✓ Hash chain verified" if chain_valid else "✕ Hash chain invalid",
        ),
        unsafe_allow_html=True,
    )
    if not events:
        st.info("No audit events were recorded for this run.")
        return
    for event in events:
        step = html.escape(str(event["step"]))
        tool = html.escape(str(event["tool"])) if event["tool"] else "System"
        timestamp = html.escape(str(event["timestamp"]))
        reasoning = html.escape(str(event["reasoning"] or "No reasoning recorded."))
        decision = html.escape(str(event["decision"] or ""))
        st.markdown(
            '<div class="timeline-item"><span class="timeline-dot"></span>'
            f'<div class="timeline-heading">{step}</div>'
            f'<div class="timeline-meta">{timestamp} · {tool}'
            f"{' · ' + decision if decision else ''}</div>"
            f'<div class="timeline-reason">{reasoning}</div></div>',
            unsafe_allow_html=True,
        )


def _render_metrics(st) -> None:
    st.title("Metrics")
    metrics = load_metrics()
    _render_metric_cards(st, metrics)
    st.caption(
        "Time saved is an estimate using MINUTES_SAVED_PER_EMAIL; success rate is "
        "executed actions divided by completed action outcomes."
    )
    _render_time_comparison(st)


def main() -> None:
    """Render the operational dashboard with sidebar navigation."""
    import streamlit as st

    st.set_page_config(
        page_title="Deadline Autopilot",
        page_icon="⏱️",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    st.markdown(_CUSTOM_CSS, unsafe_allow_html=True)
    notice = st.session_state.pop("approval_notice", None)
    if notice:
        st.success(notice)
    review_notice = st.session_state.pop("review_notice", None)
    if review_notice:
        st.success(review_notice)

    with st.sidebar:
        st.markdown(
            '<div class="brand-mark"><span class="brand-emoji">⏱️</span>'
            '<div><div class="brand-name">Deadline Autopilot</div>'
            '<div class="brand-subtitle">Inbox automation · human controlled</div></div></div>',
            unsafe_allow_html=True,
        )
        page = st.radio(
            "Navigation",
            [
                "Overview",
                "Approvals queue",
                "Quarantined emails",
                "Audit timeline",
                "Metrics",
            ],
            label_visibility="collapsed",
        )
        st.divider()
        if st.button("↻  Refresh data", use_container_width=True):
            st.rerun()
        st.caption("Mock mode · local data")

    if page == "Overview":
        _render_live_runs(st)
    elif page == "Approvals queue":
        st.title("Approvals queue")
        _render_approvals(st)
    elif page == "Quarantined emails":
        _render_quarantined_emails(st)
    elif page == "Audit timeline":
        _render_audit_timeline(st)
    else:
        _render_metrics(st)


if __name__ == "__main__":
    main()
