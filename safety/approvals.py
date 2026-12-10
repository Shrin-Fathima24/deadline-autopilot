"""Human decisions for pending actions; approved execution remains checkpoint-gated."""

import json
from datetime import datetime, timezone
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.models import Action, Approval, ApprovalPayload, Run
from audit.recorder import record_event
from safety.checkpoint import RateLimiter, checkpoint
from safety.pii import redact_pii
from tools.registry import build_registry


class ApprovalNotFoundError(LookupError):
    """The requested approval does not exist."""


class ApprovalConflictError(ValueError):
    """The requested approval is not in a state that can be decided."""


def list_pending_approvals(session: Session) -> list[dict[str, Any]]:
    """List pending decisions using only the already-redacted action input."""
    records = session.execute(
        select(Approval, Action)
        .join(Action, Approval.action_id == Action.id)
        .where(Approval.status == "pending")
        .order_by(Approval.requested_at, Approval.id)
    )
    return [
        {
            "approval_id": approval.id,
            "action_id": action.id,
            "run_id": action.run_id,
            "tool_name": action.tool_name,
            "status": approval.status,
            "args": json.loads(action.input_json),
            "reasoning": action.reason,
            "requested_at": approval.requested_at.isoformat(),
        }
        for approval, action in records
    ]


def _update_run_status(session: Session, run_id: int) -> None:
    run = session.get(Run, run_id)
    if run is None:
        return
    pending_count = session.scalar(
        select(func.count())
        .select_from(Approval)
        .join(Action, Approval.action_id == Action.id)
        .where(Action.run_id == run_id, Approval.status == "pending")
    )
    run.status = "awaiting_approval" if pending_count else "completed"
    if not pending_count:
        run.completed_at = datetime.now(timezone.utc)


def decide_approval(
    session: Session,
    approval_id: int,
    *,
    decision: Literal["approved", "rejected"],
    decision_note: str = "",
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Resolve one pending action and execute only an approved action via checkpoint."""
    settings = settings or get_settings()
    approval = session.scalar(
        select(Approval).where(Approval.id == approval_id).with_for_update()
    )
    if approval is None:
        raise ApprovalNotFoundError(f"Approval {approval_id} does not exist")
    if approval.status != "pending":
        raise ApprovalConflictError(f"Approval {approval_id} is already {approval.status}")
    action = session.get(Action, approval.action_id)
    payload = session.get(ApprovalPayload, approval.id)
    if action is None or payload is None:
        raise ApprovalConflictError("Approval action payload is unavailable")

    safe_note = redact_pii(decision_note).text
    approval.status = decision
    approval.decided_at = datetime.now(timezone.utc)
    approval.decision_note = safe_note
    action.status = decision
    record_event(
        session,
        event_type=f"approval.{decision}",
        actor="human",
        details={"approval_id": approval.id, "action_id": action.id, "decision_note": safe_note},
        run_id=action.run_id,
        step="human_decision",
        tool=action.tool_name,
        args=json.loads(payload.args_json),
        decision=decision,
        reasoning=safe_note or action.reason,
    )
    session.commit()

    if decision == "rejected":
        session.delete(payload)
        _update_run_status(session, action.run_id)
        session.commit()
        return {"approval_id": approval.id, "action_id": action.id, "status": "rejected"}

    try:
        result = checkpoint(
            payload.agent_id,
            action.tool_name,
            json.loads(payload.args_json),
            session=session,
            settings=settings,
            registry=build_registry(settings),
            rate_limiter=RateLimiter(
                settings.tool_rate_limit_count,
                settings.tool_rate_limit_window_seconds,
            ),
            approval_id=approval.id,
        )
    except Exception:
        if approval.status != "execution_failed":
            approval.status = "execution_failed"
            action.status = "execution_denied"
            record_event(
                session,
                event_type="approval.execution_denied",
                actor="system",
                details={"approval_id": approval.id, "action_id": action.id},
                run_id=action.run_id,
                step="approved_execution",
                tool=action.tool_name,
                args=json.loads(payload.args_json),
                decision="denied",
                reasoning="Approved execution failed before tool execution",
            )
        _update_run_status(session, action.run_id)
        session.commit()
        raise
    if result["status"] != "executed":
        reason = str(result.get("reason", result["status"]))
        approval.status = "execution_failed"
        action.status = "execution_denied"
        record_event(
            session,
            event_type="approval.execution_denied",
            actor="system",
            details={"approval_id": approval.id, "action_id": action.id},
            run_id=action.run_id,
            step="approved_execution",
            tool=action.tool_name,
            args=json.loads(payload.args_json),
            decision="denied",
            reasoning=reason,
        )
        _update_run_status(session, action.run_id)
        session.commit()
        raise ApprovalConflictError(f"Approved action could not execute: {reason}")
    session.delete(payload)
    _update_run_status(session, action.run_id)
    session.commit()
    return {
        "approval_id": approval.id,
        "action_id": action.id,
        "status": "executed",
        "result": result.get("result"),
    }
