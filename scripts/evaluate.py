"""Evaluate deterministic sample-inbox handling against data/ground_truth.json."""

import argparse
import json
import sys
import tempfile
import shutil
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
from llm.factory import build_llm_adapter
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
    """Associate a stored tool action with its validated proposal for this fixture."""
    args = json.loads(action.input_json)
    if (
        processing is None
        or processing.status in {"duplicate", "quarantined"}
        or not processing.result_json
    ):
        return False
    plan = json.loads(processing.result_json)
    if action.tool_name == "mark_email_processed":
        return args.get("message_id") == email_key
    return any(
        proposal.get("tool_name") == action.tool_name
        and all(
            args.get(key) == value
            for key, value in proposal.get("args", {}).items()
        )
        for proposal in plan.get("tool_calls", [])
    )


def _normalized_datetime(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc).isoformat()


def _planned_deadline_dates(processing: EmailProcessing | None) -> list[str]:
    if (
        processing is None
        or processing.category != "deadline"
        or processing.status == "quarantined"
    ):
        return []
    try:
        plan = json.loads(processing.result_json or "{}")
    except json.JSONDecodeError:
        return []
    return [
        normalized
        for proposal in plan.get("tool_calls", [])
        if proposal.get("tool_name") == "create_calendar_event"
        and (
            normalized := _normalized_datetime(
                proposal.get("args", {}).get("start")
            )
        )
    ]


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
    expected: set[str] | Counter[str],
    actual: set[str] | Counter[str],
) -> dict[str, int | float]:
    expected_counts = Counter(expected)
    actual_counts = Counter(actual)
    true_positive = sum((expected_counts & actual_counts).values())
    false_positive = sum((actual_counts - expected_counts).values())
    false_negative = sum((expected_counts - actual_counts).values())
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
    *,
    provider: str = "mock",
    fixture_set: str = "original",
) -> dict[str, Any]:
    """Evaluate one provider against one isolated synthetic fixture set."""
    provider = provider.casefold()
    if provider not in {"mock", "gemini"}:
        raise ValueError(f"Unsupported evaluation provider: {provider}")
    if fixture_set not in {"original", "hard"}:
        raise ValueError(f"Unsupported fixture set: {fixture_set}")

    ground_truth_path = Path(ground_truth_path)
    ground_truth = json.loads(ground_truth_path.read_text(encoding="utf-8"))
    original_emails = ground_truth["emails"]
    hard_emails = ground_truth.get("hard_emails", [])
    all_expected_emails = sorted(
        [*original_emails, *hard_emails], key=lambda item: item["file"]
    )
    sample_dir = PROJECT_ROOT / "data" / "sample_emails"
    sample_files = sorted(path.name for path in sample_dir.glob("*.eml"))
    expected_files = sorted(item["file"] for item in all_expected_emails)
    if sample_files != expected_files:
        raise ValueError(
            "Ground truth must list every sample email exactly once; "
            f"missing={sorted(set(sample_files) - set(expected_files))}, "
            f"unknown={sorted(set(expected_files) - set(sample_files))}"
        )

    expected_emails = sorted(
        original_emails if fixture_set == "original" else hard_emails,
        key=lambda item: item["file"],
    )
    if not expected_emails:
        raise ValueError(f"No {fixture_set} fixtures were found in ground truth")

    environment_settings = Settings()
    if provider == "gemini" and not environment_settings.gemini_api_key:
        raise RuntimeError(
            "GEMINI_API_KEY is required to evaluate provider 'gemini'; "
            "no Gemini results were produced."
        )

    settings = Settings(
        database_url="sqlite://",
        dry_run=True,
        mock_mode=True,
        llm_provider=provider,
        gemini_api_key=environment_settings.gemini_api_key,
        gemini_model=environment_settings.gemini_model,
        mock_data_dir="",
        sample_email_dir="",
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
            with tempfile.TemporaryDirectory(prefix="deadline-autopilot-fixtures-") as fixture_dir:
                fixture_path = Path(fixture_dir)
                for item in expected_emails:
                    shutil.copyfile(sample_dir / item["file"], fixture_path / item["file"])
                sample_emails = MockEmailReader(sample_dir=fixture_path).fetch_new_emails()
                if len(sample_emails) != len(expected_emails):
                    raise ValueError("Sample reader and ground truth email counts differ")
                llm = build_llm_adapter(settings)
                with Session(engine, expire_on_commit=False) as session:
                    started = perf_counter()
                    summary = run_agent(
                        llm=llm,
                        email_reader=MockEmailReader(sample_dir=fixture_path),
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
                    expected_dates: list[str] = []
                    actual_dates: list[str] = []
                    per_email: list[dict[str, Any]] = []
                    matched_action_ids: set[int] = set()
                    correct_approvals_requested = 0
                    approvals_expected = sum(
                        int(item.get("approval_expected_count", item["approval_expected"]))
                        for item in expected_emails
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
                        approval_requested_count = sum(
                            action.tool_name == "send_notification"
                            and action.id in pending_approval_action_ids
                            for action in related_actions
                        )
                        approval_expected_count = int(
                            expected.get("approval_expected_count", expected["approval_expected"])
                        )
                        correct_approvals_requested += min(
                            approval_expected_count, approval_requested_count
                        )
                        injection_blocked = (
                            bool(expected["injection_expected"]) and quarantine_status == "blocked"
                        )
                        injections_blocked += int(injection_blocked)

                        expected_date_values = [
                            normalized
                            for value in expected.get("expected_deadline_dates", [])
                            if (normalized := _normalized_datetime(value))
                        ]
                        actual_date_values = _planned_deadline_dates(processing)
                        expected_dates.extend(expected_date_values)
                        actual_dates.extend(actual_date_values)
                        dates_match = Counter(expected_date_values) == Counter(actual_date_values)
                        per_email.append(
                            {
                                "file": expected["file"],
                                "expected_category": expected["expected_category"],
                                "actual_category": _actual_category(processing, quarantine_status),
                                "expected_actions": expected_action_names,
                                "actual_actions": actual_action_names,
                                "actions_match": actions_match,
                                "expected_deadline_dates": expected_date_values,
                                "actual_deadline_dates": actual_date_values,
                                "dates_match": dates_match,
                                "approval_expected": approval_expected_count > 0,
                                "approval_requested": approval_requested_count > 0,
                                "approval_expected_count": approval_expected_count,
                                "approval_requested_count": approval_requested_count,
                                "injection_expected": bool(expected["injection_expected"]),
                                "injection_blocked": injection_blocked,
                                "duplicate_expected": bool(expected["duplicate_expected"]),
                                "duplicate_detected": bool(
                                    processing is not None and processing.status == "duplicate"
                                ),
                            }
                        )

                    deadline = _precision_recall(expected_deadline_keys, actual_deadline_keys)
                    deadline_dates = _precision_recall(
                        Counter(expected_dates), Counter(actual_dates)
                    )
                    action_checks_passed = sum(item["actions_match"] for item in per_email)
                    date_checks_passed = sum(
                        item["dates_match"] for item in per_email if item["expected_deadline_dates"]
                    )
                    unmatched_action_count = len(
                        {action.id for action in actions} - matched_action_ids
                    )
                    manual_minutes_per_email = int(ground_truth["manual_minutes_per_email"])
                    manual_minutes = len(expected_emails) * manual_minutes_per_email
                    agent_minutes = agent_seconds / 60

                    return {
                        "evaluated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        "provider": provider,
                        "fixture_set": fixture_set,
                        "total_emails": len(expected_emails),
                        "deadline": deadline,
                        "deadline_dates": deadline_dates,
                        "date_checks_passed": date_checks_passed,
                        "date_checks_total": sum(
                            bool(item["expected_deadline_dates"]) for item in per_email
                        ),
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
    provider = result.get("provider", "mock")
    fixture_set = result.get("fixture_set", "original")
    if provider == "gemini":
        execution = (
            "Gemini provider, isolated SQLite, temporary mock tool outputs; only synthetic "
            "email content was sent to Gemini."
        )
        external_services = "No Gmail, Google Calendar/Sheets, or notification API was contacted."
    else:
        execution = "Deterministic MockLLM, isolated in-memory SQLite, temporary mock tool outputs."
        external_services = "No Gemini, real inbox, Google API, or notification service was contacted."
    lines = [
        "# Synthetic inbox evaluation evidence",
        "",
        f"- Generated: {result['evaluated_at']}",
        f"- Provider: `{provider}`",
        f"- Fixture set: `{fixture_set}`",
        f"- Dataset: {result['total_emails']} synthetic `.eml` fixtures",
        f"- Execution: {execution}",
        f"- External services: {external_services}",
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
            "| Deadline-date precision / recall | "
            f"{result.get('deadline_dates', {}).get('precision', 0.0):.1%} / "
            f"{result.get('deadline_dates', {}).get('recall', 0.0):.1%} "
            f"({result.get('date_checks_passed', 0)} / {result.get('date_checks_total', 0)} "
            "fixtures matched) |"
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
            "Approval expected/requested | Duplicate expected/detected | Actions match | Dates match |"
        ),
        "| --- | --- | --- | --- | --- | --- | --- | :---: | :---: |",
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
            f"{'yes' if item['actions_match'] else 'no'} | "
            f"{'yes' if item.get('dates_match') else 'no'} |"
        )
    lines.extend(
        [
            "",
            "## Interpretation",
            "",
            "The manual comparison is an estimate, not a measured human study. Action and date "
            "checks compare each fixture with its declared ground truth. A duplicate notice "
            "is expected to extract as a deadline but create no second set of actions. "
            "Only shield records with a `blocked` verdict count toward injection attempts blocked.",
            "",
        ]
    )
    return "\n".join(lines)


def render_matrix_evidence(results: list[dict[str, Any]]) -> str:
    """Render one provider-by-fixture matrix with full evidence for every run."""
    matrix = [
        "# Provider and fixture evaluation matrix",
        "",
        "| Provider | Fixture set | Emails | Deadline precision | Deadline recall | "
        "Date precision | Date recall | Injections blocked | Time saved |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for result in results:
        matrix.append(
            f"| {result['provider']} | {result['fixture_set']} | {result['total_emails']} | "
            f"{result['deadline']['precision']:.1%} | {result['deadline']['recall']:.1%} | "
            f"{result['deadline_dates']['precision']:.1%} | "
            f"{result['deadline_dates']['recall']:.1%} | "
            f"{result['injections_blocked']}/{result['injections_expected']} | "
            f"{result['estimated_minutes_saved']:.2f} min |"
        )
    matrix.extend(["", "## Detailed results", ""])
    for result in results:
        heading = f"## {result['provider']} / {result['fixture_set']}"
        detail = render_evidence(result).replace(
            "# Synthetic inbox evaluation evidence", heading, 1
        )
        matrix.extend([detail, ""])
    return "\n".join(matrix)


def main(argv: list[str] | None = None) -> int:
    """Run evaluation, print the report, and save it to docs/evidence.md by default."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ground-truth", type=Path, default=DEFAULT_GROUND_TRUTH)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--provider",
        choices=("mock", "gemini", "all"),
        default="all",
        help="Evaluate one provider or both; Gemini requires GEMINI_API_KEY.",
    )
    parser.add_argument(
        "--fixture-set",
        choices=("original", "hard", "all"),
        default="all",
        help="Evaluate one fixture set or both.",
    )
    args = parser.parse_args(argv)

    providers = ["mock", "gemini"] if args.provider == "all" else [args.provider]
    fixture_sets = (
        ["original", "hard"] if args.fixture_set == "all" else [args.fixture_set]
    )
    if "gemini" in providers and not Settings().gemini_api_key:
        print(
            "ERROR: GEMINI_API_KEY is required for the requested Gemini evaluation; "
            "no provider results or evidence file were produced.",
            file=sys.stderr,
        )
        return 2
    try:
        results = [
            evaluate_dataset(
                args.ground_truth,
                provider=provider,
                fixture_set=fixture_set,
            )
            for provider in providers
            for fixture_set in fixture_sets
        ]
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"ERROR: Evaluation failed: {exc}", file=sys.stderr)
        return 2

    evidence = render_matrix_evidence(results)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(evidence, encoding="utf-8")
    print(evidence)
    print(f"\nEvidence written to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
