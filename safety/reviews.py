"""Human-corrected clarification submissions, executed through the tool checkpoint."""

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.models import EmailProcessing, ReviewItem, Run
from audit.recorder import record_event
from safety.checkpoint import RateLimiter, checkpoint
from tools.registry import build_registry


class ReviewNotFoundError(LookupError):
    """The requested clarification item does not exist."""


class ReviewConflictError(ValueError):
    """The clarification item cannot be resubmitted in its current state."""


def resubmit_review(
    session: Session,
    review_id: int,
    corrected_at: datetime,
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Create the human-corrected calendar and sheet actions through checkpoint()."""
    settings = settings or get_settings()
    if corrected_at.tzinfo is None or corrected_at.utcoffset() is None:
        raise ValueError("corrected date and time must include a timezone")

    review = session.scalar(
        select(ReviewItem).where(ReviewItem.id == review_id).with_for_update()
    )
    if review is None:
        raise ReviewNotFoundError(f"Clarification item {review_id} does not exist")
    if review.status != "pending":
        raise ReviewConflictError(
            f"Clarification item {review_id} is already {review.status}"
        )
    processing = session.get(EmailProcessing, review.processing_id)
    if processing is None or not processing.title:
        raise ReviewConflictError("Clarification item is missing its extracted title")

    corrected_at = corrected_at.astimezone(timezone.utc).astimezone(corrected_at.tzinfo)
    run = Run(status="started", summary=f"Human resubmission for review {review_id}")
    session.add(run)
    session.flush()
    review.status = "resubmitting"
    session.commit()

    event_end = corrected_at + timedelta(minutes=15)
    proposals = [
        (
            "create_calendar_event",
            {
                "title": processing.title,
                "start": corrected_at.isoformat(),
                "end": event_end.isoformat(),
                "description": review.redacted_content[:1000],
            },
            "Create a calendar entry using the human-corrected date and time.",
        ),
        (
            "append_sheet_row",
            {
                "spreadsheet_id": settings.spreadsheet_id,
                "values": [
                    processing.title,
                    corrected_at.isoformat(),
                    processing.course or "",
                    processing.priority or "medium",
                ],
            },
            "Update the deadline tracker with the human-corrected date and time.",
        ),
        (
            "mark_email_processed",
            {
                "message_id": processing.idempotency_key,
                "subject": processing.title,
            },
            "Record the clarified email as processed.",
        ),
    ]
    results: list[dict[str, Any]] = []
    registry = build_registry(settings)
    limiter = RateLimiter(
        settings.tool_rate_limit_count,
        settings.tool_rate_limit_window_seconds,
    )
    try:
        for tool_name, args, reasoning in proposals:
            result = checkpoint(
                "email_processor",
                tool_name,
                args,
                reasoning=reasoning,
                run_id=run.id,
                session=session,
                settings=settings,
                registry=registry,
                rate_limiter=limiter,
            )
            results.append({"tool_name": tool_name, **result})
            if result["status"] != "executed":
                raise ReviewConflictError(
                    f"Checkpoint did not execute {tool_name}: "
                    f"{result.get('reason', result['status'])}"
                )
    except Exception as exc:
        review.status = "resubmission_failed"
        run.status = "failed"
        run.completed_at = datetime.now(timezone.utc)
        record_event(
            session,
            event_type="review.resubmission_failed",
            actor="human",
            details={
                "review_id": review.id,
                "processing_id": processing.id,
                "error_type": type(exc).__name__,
            },
            run_id=run.id,
            step="clarification_resubmission",
            decision="failed",
            reasoning="A checkpointed action failed; inspect the action audit before retrying.",
        )
        session.commit()
        raise

    processing.category = "deadline"
    processing.date = corrected_at.isoformat()
    processing.status = "completed"
    processing.result_json = json.dumps(
        {
            "category": "deadline",
            "title": processing.title,
            "date": corrected_at.isoformat(),
            "course": processing.course,
            "priority": processing.priority or "medium",
            "tool_calls": [
                {"tool_name": name, "args": args, "reasoning": reasoning}
                for name, args, reasoning in proposals
            ],
            "resubmitted_by_human": True,
        },
        sort_keys=True,
    )
    review.status = "resubmitted"
    run.status = "completed"
    run.completed_at = datetime.now(timezone.utc)
    record_event(
        session,
        event_type="review.resubmitted",
        actor="human",
        details={
            "review_id": review.id,
            "processing_id": processing.id,
            "corrected_at": corrected_at.isoformat(),
            "action_ids": [result.get("action_id") for result in results],
        },
        run_id=run.id,
        step="clarification_resubmission",
        decision="resubmitted",
        reasoning="The user supplied the corrected deadline date and time.",
    )
    session.commit()
    return {
        "review_id": review.id,
        "run_id": run.id,
        "status": "resubmitted",
        "corrected_at": corrected_at.isoformat(),
        "actions": results,
    }
