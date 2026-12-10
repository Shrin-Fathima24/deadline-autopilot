"""Print the audit timeline for one agent run and verify the global hash chain."""

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.models import AuditEvent
from audit.recorder import verify_audit_chain


def format_run_timeline(run_id: int, events: Sequence[AuditEvent]) -> str:
    """Render one run's structured events with audit-chain verification status."""
    ordered = sorted(events, key=lambda event: event.id or 0)
    run_events = [
        event
        for event in ordered
        if json.loads(event.details_json).get("run_id") == run_id
    ]
    lines = [f"Run {run_id} audit timeline", f"Hash chain: {'VALID' if verify_audit_chain(list(ordered)) else 'INVALID'}"]
    if not run_events:
        lines.append("No audit events found for this run.")
        return "\n".join(lines)

    for event in run_events:
        payload = json.loads(event.details_json)
        timestamp = payload.get("timestamp", event.created_at.isoformat())
        step = payload.get("step") or event.event_type
        tool = payload.get("tool")
        decision = payload.get("decision")
        lines.append(f"- {timestamp} | {step}" + (f" | {tool}" if tool else ""))
        lines.append(f"  Event: {event.event_type}; actor: {event.actor}")
        if decision:
            lines.append(f"  Decision: {decision}")
        if payload.get("reasoning"):
            lines.append(f"  Reasoning: {payload['reasoning']}")
        if payload.get("args") is not None:
            lines.append(f"  Args: {json.dumps(payload['args'], sort_keys=True)}")
        if payload.get("result") is not None:
            lines.append(f"  Result: {json.dumps(payload['result'], sort_keys=True)}")
        lines.append(f"  Event hash: {payload.get('event_hash', 'legacy/unhashed')}")
    return "\n".join(lines)


def main(argv: list[str] | None = None, *, session: Session | None = None) -> int:
    """CLI entry point: `python scripts/replay_run.py <run_id>`."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id", type=int)
    args = parser.parse_args(argv)
    owns_session = session is None
    db = session or SessionLocal()
    try:
        events = list(db.scalars(select(AuditEvent).order_by(AuditEvent.id)))
        print(format_run_timeline(args.run_id, events))
        return 0
    finally:
        if owns_session:
            db.close()


if __name__ == "__main__":
    raise SystemExit(main())
