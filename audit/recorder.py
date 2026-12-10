"""Persist structured, append-only audit events."""

import json
from typing import Any

from sqlalchemy.orm import Session

from app.models import AuditEvent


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
        actor=actor,
        details_json=json.dumps(details, sort_keys=True, default=str),
    )
    session.add(event)
    session.flush()
    return event
