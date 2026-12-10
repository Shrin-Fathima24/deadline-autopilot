"""Persist structured, PII-redacted audit events with a tamper-evident hash chain."""

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AuditEvent
from safety.pii import redact_for_log

_GENESIS_HASH = "0" * 64


def _canonical_json(value: dict[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat()


def _legacy_anchor(event: AuditEvent) -> str:
    """Anchor a new chain after pre-chain records without pretending to verify their past."""
    material = {
        "id": event.id,
        "event_type": event.event_type,
        "actor": event.actor,
        "details_json": event.details_json,
        "created_at": _timestamp(event.created_at),
    }
    return hashlib.sha256(_canonical_json(material).encode("utf-8")).hexdigest()


def record_event(
    session: Session,
    *,
    event_type: str,
    actor: str,
    details: dict[str, Any],
    run_id: int | None = None,
    step: str | None = None,
    tool: str | None = None,
    args: Any = None,
    decision: str | None = None,
    reasoning: str | None = None,
    result: Any = None,
) -> AuditEvent:
    """Append an immutable event with normalized metadata and chained SHA-256 hash."""
    safe_details = redact_for_log(details)
    event_run_id = run_id if run_id is not None else safe_details.get("run_id")
    event_step = step or safe_details.get("step") or event_type
    event_tool = tool or safe_details.get("tool") or safe_details.get("tool_name")
    event_args = redact_for_log(args if args is not None else safe_details.get("args"))
    event_decision = decision or safe_details.get("decision") or safe_details.get("status")
    event_reasoning = redact_for_log(
        reasoning if reasoning is not None else safe_details.get("reasoning") or safe_details.get("reason")
    )
    event_result = redact_for_log(result if result is not None else safe_details.get("result"))
    created_at = datetime.now(timezone.utc)
    previous = session.scalar(select(AuditEvent).order_by(AuditEvent.id.desc()).limit(1))
    if previous is None:
        previous_hash = _GENESIS_HASH
    else:
        previous_data = json.loads(previous.details_json)
        previous_hash = previous_data.get("event_hash") or _legacy_anchor(previous)

    content = {
        "timestamp": _timestamp(created_at),
        "run_id": event_run_id,
        "step": event_step,
        "tool": event_tool,
        "args": event_args,
        "decision": event_decision,
        "reasoning": event_reasoning,
        "result": event_result,
        "event_type": event_type,
        "actor": str(redact_for_log(actor)),
        "details": safe_details,
        "previous_hash": previous_hash,
    }
    event_hash = hashlib.sha256(_canonical_json(content).encode("utf-8")).hexdigest()
    stored_data = {**content, "event_hash": event_hash}
    event = AuditEvent(
        event_type=event_type,
        actor=content["actor"],
        details_json=_canonical_json(stored_data),
        created_at=created_at,
    )
    session.add(event)
    session.flush()
    return event


def verify_audit_chain(events: list[AuditEvent]) -> bool:
    """Verify hash links and event contents in ID order."""
    previous_hash = _GENESIS_HASH
    for event in sorted(events, key=lambda item: item.id or 0):
        stored = json.loads(event.details_json)
        event_hash = stored.get("event_hash")
        if not event_hash:
            previous_hash = _legacy_anchor(event)
            continue
        if stored.get("previous_hash") != previous_hash:
            return False
        content = {key: value for key, value in stored.items() if key != "event_hash"}
        expected = hashlib.sha256(_canonical_json(content).encode("utf-8")).hexdigest()
        if expected != event_hash:
            return False
        previous_hash = event_hash
    return True
