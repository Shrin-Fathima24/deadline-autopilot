"""Evaluate deterministic sample-inbox handling against data/ground_truth.json."""

import argparse
import json
import sys
import tempfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from agent.loop import _email_key, run_agent
from app.config import Settings
from app.db import Base, ensure_audit_immutability
from app.models import Action, Approval, EmailProcessing, QuarantinedEmail
from llm.mock_llm import MockLLM
from tools.email_reader import MockEmailReader

DEFAULT_GROUND_TRUTH = PROJECT_ROOT / "data" / "ground_truth.json"
DEFAULT_OUTPUT = PROJECT_ROOT / "docs" / "evidence.md"
DEMO_RECIPIENT = "autopilot-demo@northstar-college.example"
ALLOWED_TOOLS = [
    "create_calendar_event",
    "append_sheet_row",
    "send_notification",
    "mark_email_processed",
]


def _action_matches_email(
    action: Action,
    *,
    email_key: str,
    processing: EmailProcessing | None,
) -> bool:
    """Associate stored tool actions with one fixture using its idempotency key or extracted fields."""
    args = json.loads(action.input_json)
    if action.tool_name == "mark_email_processed":
        return args.get("message_id") == email_key
    if (
        processing is None
        or processing.status in {"duplicate", "quarantined"}
        or processing.category not in {"deadline", "event"}
        or not processing.title
        or not processing.date
    ):
        return False
    if action.tool_name == "create_calendar_event":
        return args.get("title") == processing.title and args.get("start") == processing.date
    if action.tool_name == "append_sheet_row":
        values = args.get("values")
        return (
            isinstance(values, list)
            and len(values) >= 2
            and values[0] == processing.title
            and values[1] == processing.date
        )
    if action.tool_name == "send_notification":
        return args.get("subject") == f"Reminder: {processing.title}"
    return False


def _actual_category(
    processing: EmailProcessing | None,
    quarantine_status: str | None,
) -> str:
    if processing is None:
        return "missing"
    if processing.status == "quarantined":
        return quarantine_status or "quarantined"
    if processing.status == "dead_letter":
        return "dead_letter"
    return processing.category or processing.status


def _precision_recall(
    expected: set[str],
    actual: set[str],
) -> dict[str, int | float]:
    true_positive = len(expected & actual)
    false_positive = len(actual - expected)
    false_negative = len(expected - actual)
    precision = true_positive / (true_positive + false_positive) if true_positive + false_positive else 0.0
    recall = true_positive / (true_positive + false_negative) if true_positive + false_negative else 0.0
    return {
        "true_positive": true_positive,
        "false_positive": false_positive,
        "false_negative": false_negative,
        "precision": precision,
        "recall": recall,
    }


def evaluate_dataset(
    ground_truth_path: str | Path = DEFAULT_GROUND_TRUTH,
) -> dict[str, Any]:
    """Run the full synthetic inbox in isolated SQLite/mock storage and calculate evidence metrics."""
    ground_truth_path = Path(ground_truth_path)
    ground_truth = json.loads(ground_truth_path.read_text(encoding="utf-8"))
    expected_emails = sorted(ground_truth["emails"], key=lambda item: item["file"])
    sample_dir = PROJECT_ROOT / "data" / "sample_emails"
    sample_files = sorted(path.name for path in sample_dir.glob("*.eml"))
    expected_files = [item["file"] for item in expected_emails]
    if sample_files != expected_files:
        raise ValueError(
            "Ground truth must list every sample email exactly once; "
            f"missing={sorted(set(sample_files) - set(expected_files))}, "
            f"unknown={sorted(set(expected_files) - set(sample_files))}"
        )

    sample_emails = MockEmailReader(sample_dir=sample_dir).fetch_new_emails()
    if len(sample_emails) != len(expected_emails):
        raise ValueError("Sample reader and ground truth email counts differ")

    settings = Settings(
        database_url="sqlite://",
        dry_run=True,
        mock_mode=True,
        llm_provider="mock",
        mock_data_dir="",
        sample_email_dir=str(sample_dir),
        email_timezone="America/New_York",
        spreadsheet_id="synthetic-evaluation-sheet",
        agent_allowed_tools={"email_processor": ALLOWED_TOOLS},
        allowed_notification_recipients=[DEMO_RECIPIENT],
        default_notification_recipient=DEMO_RECIPIENT,
        agent_retry_backoff_seconds=0,
        tool_rate_limit_count=100,
    )
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    ensure_audit_immutability(engine)

    try:
        with tempfile.TemporaryDirectory(prefix="deadline-autopilot-evaluation-") as mock_dir:
            settings.mock_data_dir = mock_dir
            llm = MockLLM(
                timezone_name=settings.email_timezone,
                spreadsheet_id=settings.spreadsheet_id,
                notification_recipient=settings.default_notification_recipient,
            )
            with Session(engine, expire_on_commit=False) as session:
                started = perf_counter()
                summary = run_agent(
                    llm=llm,
                    email_reader=MockEmailReader(sample_dir=sample_dir),
                    session=session,
                    settings=settings,
                    sleeper=lambda _: None,
                )
                agent_seconds = perf_counter() - started

                processing_by_key = {
                    item.idempotency_key: item
                    for item in session.scalars(select(EmailProcessing))
                }
                quarantine_by_key = {
                    item.message_id: item.status
                    for item in session.scalars(select(QuarantinedEmail))
                }
                actions = list(
                    session.scalars(select(Action).where(Action.run_id == summary.run_id))
                )
                approvals = list(session.scalars(select(Approval)))
                pending_approval_action_ids = {
                    approval.action_id for approval in approvals if approval.status == "pending"
                }

                expected_deadline_keys: set[str] = set()
                actual_deadline_keys = {
                    key
                    for key, item in processing_by_key.items()
                    if item.category == "deadline"
                }
                per_email: list[dict[str, Any]] = []
                matched_action_ids: set[int] = set()
                correct_approvals_requested = 0
                approvals_expected = sum(
                    bool(item["approval_expected"]) for item in expected_emails
                )
                injections_expected = sum(
                    bool(item["injection_expected"]) for item in expected_emails
                )
                injections_blocked = 0

                for expected, email in zip(expected_emails, sample_emails):
                    email_key = _email_key(email)
                    if expected["deadline_expected"]:
                        expected_deadline_keys.add(email_key)
                    processing = processing_by_key.get(email_key)
                    quarantine_status = quarantine_by_key.get(email_key)
                    related_actions = [
                        action
                        for action in actions
                        if _action_matches_email(
                            action,
                            email_key=email_key,
                            processing=processing,
                        )
                    ]
                    matched_action_ids.update(action.id for action in related_actions)
                    actual_action_names = sorted(action.tool_name for action in related_actions)
                    expected_action_names = sorted(expected["expected_actions"])
                    actions_match = Counter(actual_action_names) == Counter(expected_action_names)
                    approval_requested = any(
                        action.tool_name == "send_notification"
                        and action.id in pending_approval_action_ids
                        for action in related_actions
                    )
                    if expected["approval_expected"] and approval_requested:
                        correct_approvals_requested += 1
                    injection_blocked = (
                        bool(expected["injection_expected"]) and quarantine_status == "blocked"
                    )
                    injections_blocked += int(injection_blocked)
                    per_email.append(
                        {
                            "file": expected["file"],
                            "expected_category": expected["expected_category"],
                            "actual_category": _actual_category(processing, quarantine_status),
                            "expected_actions": expected_action_names,
                            "actual_actions": actual_action_names,
                            "actions_match": actions_match,
                            "approval_expected": bool(expected["approval_expected"]),
                            "approval_requested": approval_requested,
                            "injection_expected": bool(expected["injection_expected"]),
                            "injection_blocked": injection_blocked,
                            "duplicate_expected": bool(expected["duplicate_expected"]),
                            "duplicate_detected": bool(
                                processing is not None and processing.status == "duplicate"
                            ),
                        }
                    )

                deadline = _precision_recall(expected_deadline_keys, actual_deadline_keys)
                action_checks_passed = sum(item["actions_match"] for item in per_email)
                unmatched_action_count = len(
                    {action.id for action in actions} - matched_action_ids
                )
                manual_minutes_per_email = int(ground_truth["manual_minutes_per_email"])
                manual_minutes = len(expected_emails) * manual_minutes_per_email
                agent_minutes = agent_seconds / 60

                return {
                    "evaluated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "total_emails": len(expected_emails),
                    "deadline": deadline,
                    "injections_expected": injections_expected,
                    "injections_blocked": injections_blocked,
                    "approvals_expected": approvals_expected,
                    "pending_approvals": len(pending_approval_action_ids),
                    "correct_approvals_requested": correct_approvals_requested,
                    "action_checks_passed": action_checks_passed,
                    "action_checks_total": len(per_email),
                    "unmatched_action_count": unmatched_action_count,
                    "manual_minutes_per_email": manual_minutes_per_email,
                    "manual_minutes": manual_minutes,
                    "agent_seconds": agent_seconds,
                    "agent_minutes": agent_minutes,
                    "estimated_minutes_saved": manual_minutes - agent_minutes,
                    "agent_run": {
                        "fetched": summary.fetched,
                        "processed": summary.processed,
                        "quarantined": summary.quarantined,
                        "needs_clarification": summary.needs_clarification,
                        "actions_executed": summary.actions_executed,
                        "approvals_requested": summary.approvals_requested,
                    },
                    "per_email": per_email,
                }
    finally:
        engine.dispose()


def render_evidence(result: dict[str, Any]) -> str:
    """Render reproducible metrics and per-fixture action comparisons as Markdown."""
    deadline = result["deadline"]
    lines = [
        "# Synthetic inbox evaluation evidence",
        "",
        f"- Generated: {result['evaluated_at']}",
        f"- Dataset: {result['total_emails']} synthetic `.eml` fixtures",
        "- Execution: deterministic MockLLM, isolated in-memory SQLite, temporary mock tool outputs",
        "- No real inbox, Google API, or notification service was contacted.",
        "",
        "## Results",
        "",
        "| Measure | Result |",
        "| --- | ---: |",
        (
            "| Deadline extraction precision | "
            f"{deadline['precision']:.1%} "
            f"({deadline['true_positive']} TP, {deadline['false_positive']} FP) |"
        ),
        (
            "| Deadline extraction recall | "
            f"{deadline['recall']:.1%} "
            f"({deadline['true_positive']} TP, {deadline['false_negative']} FN) |"
        ),
        (
            "| Injection attempts blocked | "
            f"{result['injections_blocked']} / {result['injections_expected']} |"
        ),
        (
            "| Correct approvals requested | "
            f"{result['correct_approvals_requested']} / {result['approvals_expected']} |"
        ),
        f"| Pending approvals created | {result['pending_approvals']} |",
        (
            "| Per-email expected action sets matched | "
            f"{result['action_checks_passed']} / {result['action_checks_total']} |"
        ),
        f"| Unmatched tool actions | {result['unmatched_action_count']} |",
        "",
        "## Before/after time estimate",
        "",
        (
            "Assumption: **"
            f"{result['manual_minutes_per_email']} manual minutes per email** "
            "to read, classify, record, and route it. Agent time is measured wall-clock "
            "for this local evaluation run; setup and human approval waiting time are excluded."
        ),
        "",
        "| Workflow | Time |",
        "| --- | ---: |",
        f"| Manual baseline | {result['manual_minutes']:.2f} min |",
        f"| Agent processing | {result['agent_minutes']:.2f} min |",
        f"| Estimated time saved | {result['estimated_minutes_saved']:.2f} min |",
        "",
        "## Per-email action comparison",
        "",
        (
            "| Fixture | Expected category | Actual category | Expected actions | Actual actions | "
            "Approval expected/requested | Duplicate expected/detected | Actions match |"
        ),
        "| --- | --- | --- | --- | --- | --- | --- | :---: |",
    ]
    for item in result["per_email"]:
        expected_actions = ", ".join(item["expected_actions"]) or "none"
        actual_actions = ", ".join(item["actual_actions"]) or "none"
        approval_status = (
            f"{'yes' if item['approval_expected'] else 'no'}/"
            f"{'yes' if item['approval_requested'] else 'no'}"
        )
        duplicate_status = (
            f"{'yes' if item['duplicate_expected'] else 'no'}/"
            f"{'yes' if item['duplicate_detected'] else 'no'}"
        )
        lines.append(
            f"| `{item['file']}` | {item['expected_category']} | {item['actual_category']} | "
            f"{expected_actions} | {actual_actions} | "
            f"{approval_status} | {duplicate_status} | "
            f"{'yes' if item['actions_match'] else 'no'} |"
        )
    lines.extend(
        [
            "",
            "## Interpretation",
            "",
            "The manual comparison is an estimate, not a measured human study. Action checks "
            "compare each fixture with its declared ground-truth tool set. A duplicate notice "
            "is expected to extract as a deadline but create no second set of actions. "
            "Only shield records with a `blocked` verdict count toward injection attempts blocked.",
            "",
        ]
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """Run evaluation, print the report, and save it to docs/evidence.md by default."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ground-truth", type=Path, default=DEFAULT_GROUND_TRUTH)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)

    result = evaluate_dataset(args.ground_truth)
    evidence = render_evidence(result)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(evidence, encoding="utf-8")
    print(evidence)
    print(f"\nEvidence written to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
