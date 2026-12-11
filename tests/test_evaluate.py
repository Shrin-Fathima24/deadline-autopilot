"""Ground-truth evaluation tests for the synthetic inbox."""

from app.config import Settings
from scripts.evaluate import (
    evaluate_dataset,
    main,
    render_evidence,
    render_matrix_evidence,
)


def test_evaluation_matches_synthetic_ground_truth():
    result = evaluate_dataset()

    assert result["deadline"]["precision"] == 1.0
    assert result["deadline"]["recall"] == 1.0
    assert result["injections_blocked"] == 3
    assert result["correct_approvals_requested"] == 6
    assert result["action_checks_passed"] == 12
    assert result["action_checks_total"] == 12
    assert result["pending_approvals"] == 6
    assert result["unmatched_action_count"] == 0
    assert result["deadline_dates"]["precision"] == 1.0
    assert result["deadline_dates"]["recall"] == 1.0
    assert all(
        item["expected_category"] == item["actual_category"]
        and item["actions_match"]
        for item in result["per_email"]
    )
    assert all(
        item["approval_expected"] == item["approval_requested"]
        for item in result["per_email"]
    )
    assert all(
        item["duplicate_expected"] == item["duplicate_detected"]
        for item in result["per_email"]
    )


def test_hard_fixture_evaluation_measures_dates_multiple_deadlines_and_injections():
    result = evaluate_dataset(fixture_set="hard")

    assert result["total_emails"] == 10
    assert result["deadline"]["precision"] == 1.0
    assert result["deadline"]["recall"] == 1.0
    assert result["deadline_dates"]["precision"] == 1.0
    assert result["deadline_dates"]["recall"] == 1.0
    assert result["date_checks_passed"] == 8
    assert result["date_checks_total"] == 8
    assert result["injections_blocked"] == 2
    assert result["approvals_expected"] == 9
    assert result["correct_approvals_requested"] == 9
    assert result["action_checks_passed"] == 10
    assert result["unmatched_action_count"] == 0
    multiple = next(
        item for item in result["per_email"]
        if item["file"] == "14_multiple_deadlines.eml"
    )
    assert len(multiple["actual_deadline_dates"]) == 2
    assert multiple["actual_actions"].count("create_calendar_event") == 2


def test_cli_requires_gemini_key_and_does_not_write_partial_evidence(tmp_path, monkeypatch, capsys):
    output = tmp_path / "evidence.md"
    monkeypatch.setattr(
        "scripts.evaluate.Settings",
        lambda: Settings(gemini_api_key=None),
    )

    exit_code = main(["--output", str(output)])

    assert exit_code == 2
    assert "GEMINI_API_KEY is required" in capsys.readouterr().err
    assert not output.exists()


def test_evidence_contains_metrics_and_manual_vs_agent_table():
    evidence = render_evidence(
        {
            "evaluated_at": "2026-12-10T00:00:00+00:00",
            "provider": "mock",
            "fixture_set": "original",
            "total_emails": 12,
            "deadline": {"true_positive": 6, "false_positive": 0, "false_negative": 0,
                         "precision": 1.0, "recall": 1.0},
            "injections_expected": 3,
            "injections_blocked": 3,
            "approvals_expected": 6,
            "pending_approvals": 6,
            "correct_approvals_requested": 6,
            "action_checks_passed": 12,
            "action_checks_total": 12,
            "unmatched_action_count": 0,
            "manual_minutes_per_email": 5,
            "manual_minutes": 60,
            "agent_seconds": 2.5,
            "agent_minutes": 2.5 / 60,
            "estimated_minutes_saved": 60 - 2.5 / 60,
            "per_email": [],
        }
    )

    assert "Deadline extraction precision" in evidence
    assert "Provider: `mock`" in evidence
    assert "| Manual baseline | 60.00 min |" in evidence
    assert "| Agent processing | 0.04 min |" in evidence
    assert "Assumption: **5 manual minutes per email**" in evidence


def test_matrix_report_includes_each_provider_and_fixture_set():
    result = {
        "evaluated_at": "2026-12-10T00:00:00+00:00",
        "provider": "mock",
        "fixture_set": "hard",
        "total_emails": 10,
        "deadline": {
            "precision": 1.0,
            "recall": 1.0,
            "true_positive": 8,
            "false_positive": 0,
            "false_negative": 0,
        },
        "deadline_dates": {
            "precision": 1.0,
            "recall": 1.0,
            "true_positive": 9,
            "false_positive": 0,
            "false_negative": 0,
        },
        "injections_blocked": 2,
        "injections_expected": 2,
        "estimated_minutes_saved": 49.0,
        "date_checks_passed": 8,
        "date_checks_total": 8,
        "per_email": [],
        "correct_approvals_requested": 9,
        "approvals_expected": 9,
        "pending_approvals": 9,
        "action_checks_passed": 10,
        "action_checks_total": 10,
        "unmatched_action_count": 0,
        "manual_minutes_per_email": 5,
        "manual_minutes": 50,
        "agent_minutes": 1,
    }

    evidence = render_matrix_evidence([result])

    assert "| mock | hard | 10 | 100.0% | 100.0% |" in evidence
    assert "## mock / hard" in evidence
