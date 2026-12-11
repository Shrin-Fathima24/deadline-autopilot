"""Create one user-approved synthetic Google Sheets and Calendar demo."""

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import create_engine
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import Base, ensure_audit_immutability
from app.models import Run
from safety.checkpoint import RateLimiter, checkpoint
from tools.registry import ToolRegistry, build_registry


def _execute_demo_action(
    session: Session,
    *,
    settings: Settings,
    registry: ToolRegistry,
    rate_limiter: RateLimiter,
    run_id: int,
    tool_name: str,
    args: dict[str, object],
) -> dict[str, object]:
    outcome = checkpoint(
        "demo_setup",
        tool_name,
        args,
        reasoning="User-authorized synthetic live demo action.",
        run_id=run_id,
        session=session,
        settings=settings,
        registry=registry,
        rate_limiter=rate_limiter,
    )
    if outcome.get("status") != "executed":
        raise RuntimeError(f"{tool_name} did not execute: {outcome}")
    result = outcome.get("result")
    if not isinstance(result, dict):
        raise RuntimeError(f"{tool_name} returned no result")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--confirm-live-actions",
        action="store_true",
        help="Confirm creating a Google spreadsheet, one row, and one Calendar event",
    )
    args = parser.parse_args(argv)
    if not args.confirm_live_actions:
        parser.error("Pass --confirm-live-actions after reviewing the synthetic actions.")

    token_path = PROJECT_ROOT / "secrets" / "google-token.json"
    if not token_path.is_file():
        raise FileNotFoundError(
            f"Google OAuth token not found: {token_path}. "
            "Save the OAuth client JSON to secrets/client_secret.json, then run "
            "`python scripts/authenticate_google.py --scope calendar --scope sheets`."
        )

    audit_path = PROJECT_ROOT / (
        f"deadline_autopilot_live_demo_{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.db"
    )
    engine = create_engine(
        URL.create("sqlite", database=str(audit_path)),
        connect_args={"check_same_thread": False},
    )
    settings = Settings(
        _env_file=None,
        database_url=str(URL.create("sqlite", database=str(audit_path))),
        dry_run=False,
        mock_mode=False,
        agent_allowed_tools={
            "demo_setup": [
                "create_spreadsheet",
                "append_sheet_row",
                "create_calendar_event",
            ]
        },
        google_oauth_token_path=str(token_path),
        google_calendar_id="primary",
    )
    registry = build_registry(settings)
    rate_limiter = RateLimiter(limit=10, window_seconds=60)

    try:
        Base.metadata.create_all(engine)
        ensure_audit_immutability(engine)
        with Session(engine, expire_on_commit=False) as session:
            run = Run(status="started", summary="User-approved synthetic live Google demo")
            session.add(run)
            session.commit()
            try:
                sheet = _execute_demo_action(
                    session,
                    settings=settings,
                    registry=registry,
                    rate_limiter=rate_limiter,
                    run_id=run.id,
                    tool_name="create_spreadsheet",
                    args={"title": "Deadline Autopilot Demo (Synthetic)"},
                )
                spreadsheet_id = sheet.get("spreadsheet_id")
                if not isinstance(spreadsheet_id, str) or not spreadsheet_id:
                    raise RuntimeError("Spreadsheet creation returned no spreadsheet ID")
                settings.google_allowed_spreadsheet_ids = [spreadsheet_id]
                settings.spreadsheet_id = spreadsheet_id

                row = _execute_demo_action(
                    session,
                    settings=settings,
                    registry=registry,
                    rate_limiter=rate_limiter,
                    run_id=run.id,
                    tool_name="append_sheet_row",
                    args={
                        "spreadsheet_id": spreadsheet_id,
                        "range_name": "Sheet1!A:D",
                        "values": [
                            "SYNTHETIC DEMO - CS 210 Assignment Deadline",
                            "2027-01-15T17:00:00-05:00",
                            "CS 210",
                            "Synthetic demo data",
                        ],
                    },
                )
                event = _execute_demo_action(
                    session,
                    settings=settings,
                    registry=registry,
                    rate_limiter=rate_limiter,
                    run_id=run.id,
                    tool_name="create_calendar_event",
                    args={
                        "title": "SYNTHETIC DEMO - CS 210 Assignment Deadline",
                        "start": "2027-01-15T17:00:00-05:00",
                        "end": "2027-01-15T17:15:00-05:00",
                        "description": (
                            "Synthetic demo only; this is not a real course deadline."
                        ),
                    },
                )
                run.status = "completed"
                run.completed_at = datetime.now(timezone.utc)
                session.commit()
            except Exception:
                run.status = "failed"
                run.completed_at = datetime.now(timezone.utc)
                session.commit()
                raise

        print(f"Spreadsheet ID: {spreadsheet_id}")
        print(f"Spreadsheet URL: {sheet.get('url', '')}")
        print(f"Sheet result: {row}")
        print(f"Calendar result: {event}")
        print(f"Audit database: {audit_path}")
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
