"""The only execution gateway for registered tools."""

import json
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Any

from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import SessionLocal
from app.models import Action, Approval, Run
from audit.recorder import record_event
from safety.pii import redact_for_log, redact_pii
from tools.registry import RiskLevel, ToolRegistry, build_registry


class RateLimiter:
    """Thread-safe sliding-window limiter scoped by agent and tool."""

    def __init__(
        self,
        limit: int | None = None,
        window_seconds: int | None = None,
    ) -> None:
        settings = get_settings()
        self.limit = limit or settings.tool_rate_limit_count
        self.window_seconds = window_seconds or settings.tool_rate_limit_window_seconds
        self._requests: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, agent_id: str, tool_name: str) -> bool:
        """Return whether this request fits the configured sliding window."""
        now = time.monotonic()
        key = (agent_id, tool_name)
        with self._lock:
            requests = self._requests[key]
            cutoff = now - self.window_seconds
            while requests and requests[0] <= cutoff:
                requests.popleft()
            if len(requests) >= self.limit:
                return False
            requests.append(now)
            return True


_default_rate_limiter = RateLimiter()


def _record_attempt(
    session: Session,
    *,
    agent_id: str,
    tool_name: str,
    args: dict[str, Any],
    status: str,
    reason: str,
) -> tuple[Run, Action]:
    safe_args = redact_for_log(args)
    run = Run(status="started", summary=f"Tool checkpoint: {tool_name}")
    session.add(run)
    session.flush()
    action = Action(
        run_id=run.id,
        tool_name=tool_name,
        status=status,
        reason=redact_pii(reason).text,
        input_json=json.dumps(safe_args, sort_keys=True, default=str),
    )
    session.add(action)
    session.flush()
    record_event(
        session,
        event_type="tool.checkpoint",
        actor=agent_id,
        details={
            "action_id": action.id,
            "tool_name": tool_name,
            "status": status,
            "reason": reason,
            "args": safe_args,
        },
    )
    session.commit()
    return run, action


def _finish_action(
    session: Session,
    *,
    run: Run,
    action: Action,
    agent_id: str,
    status: str,
    reason: str,
    result: dict[str, Any] | None = None,
) -> None:
    safe_result = redact_for_log(result) if result is not None else None
    action.status = status
    action.reason = redact_pii(reason).text
    action.result_json = json.dumps(safe_result, sort_keys=True, default=str) if safe_result is not None else None
    run.status = "completed"
    run.completed_at = datetime.now(timezone.utc)
    record_event(
        session,
        event_type=f"tool.{status}",
        actor=agent_id,
        details={
            "action_id": action.id,
            "tool_name": action.tool_name,
            "status": status,
            "reason": reason,
            "result": safe_result,
        },
    )
    session.commit()


def checkpoint(
    agent_id: str,
    tool_name: str,
    args: dict[str, Any],
    *,
    reasoning: str | None = None,
    session: Session | None = None,
    settings: Settings | None = None,
    registry: ToolRegistry | None = None,
    rate_limiter: RateLimiter | None = None,
) -> dict[str, Any]:
    """Validate, authorize, rate-limit, audit, and execute one registered tool call.

    High-risk tools are recorded as pending approvals and are not executed.
    """
    settings = settings or get_settings()
    registry = registry or build_registry(settings)
    rate_limiter = rate_limiter or _default_rate_limiter
    owns_session = session is None
    db = session or SessionLocal()
    plan_reason = f"Planner rationale: {reasoning.strip()}" if reasoning and reasoning.strip() else None
    try:
        definition = registry.get(tool_name)
        if definition is None:
            reason = "Tool is not registered"
            run, action = _record_attempt(
                db, agent_id=agent_id, tool_name=tool_name, args=args,
                status="denied", reason=reason,
            )
            _finish_action(
                db, run=run, action=action, agent_id=agent_id,
                status="denied", reason=reason,
            )
            return {"status": "denied", "reason": reason, "action_id": action.id}

        try:
            validated_args = definition.input_schema.model_validate(args)
        except (ValidationError, TypeError, ValueError) as exc:
            reason = "Tool arguments failed schema validation"
            run, action = _record_attempt(
                db, agent_id=agent_id, tool_name=tool_name, args=args,
                status="invalid", reason=reason,
            )
            _finish_action(
                db, run=run, action=action, agent_id=agent_id,
                status="invalid", reason=reason,
                result={"error_type": type(exc).__name__},
            )
            raise ValueError(f"invalid arguments for {tool_name}") from exc

        validated_data = validated_args.model_dump(mode="json")
        allowed_tools = settings.agent_allowed_tools.get(agent_id, [])
        if tool_name not in allowed_tools:
            reason = f"Agent '{agent_id}' is not allowed to use '{tool_name}'"
            run, action = _record_attempt(
                db, agent_id=agent_id, tool_name=tool_name, args=validated_data,
                status="denied", reason=reason,
            )
            _finish_action(
                db, run=run, action=action, agent_id=agent_id,
                status="denied", reason=reason,
            )
            return {"status": "denied", "reason": reason, "action_id": action.id}

        if tool_name == "send_notification":
            destination = (
                validated_args.recipient
                if validated_args.channel == "email"
                else validated_args.recipient or settings.telegram_chat_id
            )
            allowed_recipients = {
                recipient.casefold()
                for recipient in settings.allowed_notification_recipients
            }
            if not destination or destination.casefold() not in allowed_recipients:
                reason = "Notification recipient is not on the configured allowlist"
                run, action = _record_attempt(
                    db, agent_id=agent_id, tool_name=tool_name, args=validated_data,
                    status="denied", reason=reason,
                )
                _finish_action(
                    db, run=run, action=action, agent_id=agent_id,
                    status="denied", reason=reason,
                )
                return {"status": "denied", "reason": reason, "action_id": action.id}
            if validated_args.channel == "telegram":
                validated_data["recipient"] = destination

        if not rate_limiter.allow(agent_id, tool_name):
            reason = "Tool rate limit exceeded"
            run, action = _record_attempt(
                db, agent_id=agent_id, tool_name=tool_name, args=validated_data,
                status="rate_limited", reason=reason,
            )
            _finish_action(
                db, run=run, action=action, agent_id=agent_id,
                status="rate_limited", reason=reason,
            )
            return {"status": "denied", "reason": reason, "action_id": action.id}

        if definition.risk_level == RiskLevel.HIGH:
            reason = "High-risk tool requires human approval"
            if plan_reason:
                reason = f"{plan_reason}; {reason}"
            run, action = _record_attempt(
                db, agent_id=agent_id, tool_name=tool_name, args=validated_data,
                status="needs_approval", reason=reason,
            )
            approval = Approval(action_id=action.id, status="pending")
            db.add(approval)
            db.flush()
            record_event(
                db,
                event_type="tool.approval_requested",
                actor=agent_id,
                details={
                    "action_id": action.id,
                    "tool_name": tool_name,
                    "approval_id": approval.id,
                    "risk_level": definition.risk_level.value,
                },
            )
            run.status = "awaiting_approval"
            db.flush()
            db.commit()
            return {
                "status": "needs_approval",
                "action_id": action.id,
                "approval_id": approval.id,
            }

        run, action = _record_attempt(
            db, agent_id=agent_id, tool_name=tool_name, args=validated_data,
            status="executing",
            reason="; ".join(
                item for item in (plan_reason, f"Authorized; risk={definition.risk_level.value}") if item
            ),
        )
        try:
            result = definition.implementation(validated_args)
        except Exception as exc:
            reason = f"Tool execution failed: {type(exc).__name__}"
            _finish_action(
                db, run=run, action=action, agent_id=agent_id,
                status="failed", reason=reason,
                result={"error_type": type(exc).__name__},
            )
            raise

        _finish_action(
            db, run=run, action=action, agent_id=agent_id,
            status="executed",
            reason="; ".join(
                item for item in (plan_reason, f"Executed successfully; risk={definition.risk_level.value}") if item
            ),
            result=result,
        )
        return {
            "status": "executed",
            "action_id": action.id,
            "result": redact_for_log(result),
        }
    finally:
        if owns_session:
            db.close()
