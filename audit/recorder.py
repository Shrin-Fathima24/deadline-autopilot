"""Persist structured, append-only audit events."""

import json
from typing import Any

from sqlalchemy.orm import Session

from app.models import AuditEvent
from safety.pii import redact_for_log


def record_event(
    session: Session,
    *,
    event_type: str,
    actor: str,
    details: dict[str, Any],
) -> AuditEvent:
    """Add an audit event to the current transaction."""
    event = AuditEvent(
        event_type=event_type,
        actor=str(redact_for_log(actor)),
        details_json=json.dumps(redact_for_log(details), sort_keys=True, default=str),
    )
    session.add(event)
    session.flush()
    return event
