"""Ground-truth evaluation tests for the synthetic inbox."""

from scripts.evaluate import evaluate_dataset, render_evidence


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


def test_evidence_contains_metrics_and_manual_vs_agent_table():
    evidence = render_evidence(
        {
            "evaluated_at": "2026-12-10T00:00:00+00:00",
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
    assert "| Manual baseline | 60.00 min |" in evidence
    assert "| Agent processing | 0.04 min |" in evidence
    assert "Assumption: **5 manual minutes per email**" in evidence
