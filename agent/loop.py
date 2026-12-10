"""Fetch, shield, plan, and safely execute email-derived actions."""

import hashlib
import json
import re
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from agent.planner import QuarantinedEmailError, prepare_email_for_planner
from agent.schemas import EmailPlan
from app.config import Settings, get_settings
from app.db import Base, SessionLocal, ensure_audit_immutability
from app.models import Action, Approval, DeadLetter, EmailProcessing, ReviewItem, Run
from audit.recorder import record_event
from llm.base import LLMAdapter
from llm.mock_llm import MockLLM
from safety.checkpoint import RateLimiter, checkpoint
from safety.pii import redact_for_log, redact_pii
from tools.email_reader import EmailEnvelope, EmailReader, build_email_reader
from tools.registry import ToolRegistry, build_registry


@dataclass
class AgentRunSummary:
    """Counts and outcomes for one complete poll of the configured inbox."""

    run_id: int
    fetched: int = 0
    processed: int = 0
    duplicates: int = 0
    quarantined: int = 0
    needs_clarification: int = 0
    actions_executed: int = 0
    approvals_requested: int = 0
    failed: int = 0
    dead_lettered: int = 0


def _email_key(email: EmailEnvelope) -> str:
    stable_id = email.message_id.strip() or f"{email.sender}|{email.subject}|{email.body}"
    return hashlib.sha256(stable_id.encode("utf-8")).hexdigest()


def _notice_fingerprint(plan: EmailPlan) -> str | None:
    if plan.category not in {"deadline", "event"} or plan.date is None:
        return None
    normalized = json.dumps(
        [
            plan.category,
            " ".join(plan.title.casefold().split()),
            plan.date.isoformat(),
            " ".join((plan.course or "").casefold().split()),
        ],
        separators=(",", ":"),
    )
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _guard_ambiguous_numeric_date(plan: EmailPlan, email: EmailEnvelope) -> EmailPlan:
    """Override an LLM guess when a numeric date has two plausible month/day orders."""
    for match in re.finditer(
        r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b",
        f"{email.subject}\n{email.body}",
    ):
        first, second = int(match.group(1)), int(match.group(2))
        if first <= 12 and second <= 12:
            return plan.model_copy(
                update={
                    "category": "needs_clarification",
                    "date": None,
                    "confidence": min(plan.confidence, 0.3),
                    "tool_calls": [],
                }
            )
    return plan


def _make_prompt(prepared_prompt: str) -> str:
    return (
        "Classify the email as deadline, event, irrelevant, or needs_clarification. "
        "Extract title, date as timezone-aware ISO 8601 or null, course, priority "
        "(low/medium/high), and confidence from 0 to 1. Propose only relevant "
        "registered tool calls, each with schema-valid args and a short factual "
        "reasoning string. If a date is ambiguous, do not choose a date; return "
        "needs_clarification, low confidence, and no tool calls. Return exactly "
        "one JSON object matching this shape: "
        '{"category":"deadline|event|irrelevant|needs_clarification",'
        '"title":"string","date":"ISO-8601 or null","course":"string or null",'
        '"priority":"low|medium|high","confidence":0.0,'
        '"tool_calls":[{"tool_name":"name","args":{},"reasoning":"short reason"}]}.\n\n'
        + prepared_prompt
    )


def _validate_llm_plan(
    raw: str,
    *,
    registry: ToolRegistry,
    settings: Settings,
    idempotency_key: str,
    subject: str,
) -> EmailPlan:
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError:
        raise
    plan = EmailPlan.model_validate(decoded)
    for proposal in plan.tool_calls:
        definition = registry.get(proposal.tool_name)
        if definition is None:
            raise ValueError(f"LLM proposed unregistered tool '{proposal.tool_name}'")
        validated_args = definition.input_schema.model_validate(proposal.args)
        if proposal.tool_name == "send_notification":
            recipient = getattr(validated_args, "recipient", None)
            allowed = {item.casefold() for item in settings.allowed_notification_recipients}
            if not recipient or recipient.casefold() not in allowed:
                raise ValueError("LLM proposed a notification recipient outside the allowlist")
    mark_proposals = [p for p in plan.tool_calls if p.tool_name == "mark_email_processed"]
    if len(mark_proposals) > 1:
        raise ValueError("LLM may propose mark_email_processed only once")
    normalized_calls = [
        proposal
        for proposal in plan.tool_calls
        if proposal.tool_name != "mark_email_processed"
    ]
    if plan.category != "needs_clarification":
        from agent.schemas import ToolProposal

        normalized_calls.append(
            ToolProposal(
                tool_name="mark_email_processed",
                args={"message_id": idempotency_key, "subject": redact_pii(subject).text[:500]},
                reasoning="Record this email as processed without changing Gmail state.",
            )
        )
    return plan.model_copy(update={"tool_calls": normalized_calls})


def _json_with_retries(
    llm: LLMAdapter,
    prompt: str,
    *,
    attempts: int,
    registry: ToolRegistry,
    settings: Settings,
    idempotency_key: str,
    subject: str,
) -> tuple[EmailPlan, int]:
    last_error: Exception | None = None
    retry_prompt = prompt
    for attempt in range(1, attempts + 1):
        try:
            raw = llm.generate_json(retry_prompt)
            plan = _validate_llm_plan(
                raw,
                registry=registry,
                settings=settings,
                idempotency_key=idempotency_key,
                subject=subject,
            )
            return plan, attempt
        except (json.JSONDecodeError, ValidationError, TypeError, ValueError) as exc:
            last_error = exc
            retry_prompt = (
                prompt
                + "\nThe previous response was invalid. Return corrected JSON only; "
                "do not add markdown or commentary."
            )
    assert last_error is not None
    raise last_error


def _record_dead_letter(
    session: Session,
    *,
    processing: EmailProcessing,
    operation: str,
    attempts: int,
    error: Exception,
    run_id: int | None = None,
) -> None:
    safe_message = redact_pii(str(error)[:1000]).text
    record = DeadLetter(
        processing_id=processing.id,
        operation=operation,
        attempts=attempts,
        error_type=type(error).__name__,
        error_message=safe_message,
    )
    session.add(record)
    processing.status = "dead_letter"
    record_event(
        session,
        event_type="email.dead_letter",
        actor="agent",
        details={
            "processing_id": processing.id,
            "operation": operation,
            "attempts": attempts,
            "error_type": type(error).__name__,
            "error_message": safe_message,
        },
        run_id=run_id,
        step="dead_letter",
        decision="dead_letter",
        reasoning=safe_message,
    )
    session.commit()


def _route_for_review(
    session: Session,
    *,
    processing: EmailProcessing,
    email: EmailEnvelope,
    plan: EmailPlan,
    confidence_threshold: float,
    run_id: int | None = None,
) -> str:
    if plan.category == "irrelevant" and plan.confidence >= confidence_threshold:
        return "completed"
    if plan.category == "needs_clarification":
        reason = "Email contains an ambiguous date or requires clarification; no date was guessed."
        status = "needs_clarification"
    elif plan.confidence < confidence_threshold:
        reason = (
            f"Model confidence {plan.confidence:.2f} is below the "
            f"configured threshold {confidence_threshold:.2f}."
        )
        status = "needs_clarification"
    else:
        return "completed"

    redacted_content = redact_pii(f"Subject: {email.subject}\n\n{email.body}").text
    session.add(
        ReviewItem(
            processing_id=processing.id,
            status="pending",
            reason=reason,
            redacted_content=redacted_content,
        )
    )
    processing.status = status
    processing.category = plan.category
    processing.title = redact_pii(plan.title).text
    processing.date = None
    processing.course = redact_pii(plan.course or "").text or None
    processing.priority = plan.priority
    processing.confidence = plan.confidence
    processing.result_json = json.dumps(redact_for_log(plan.model_dump(mode="json")), sort_keys=True)
    record_event(
        session,
        event_type="email.needs_clarification",
        actor="agent",
        details={
            "processing_id": processing.id,
            "category": plan.category,
            "confidence": plan.confidence,
            "reason": reason,
        },
        run_id=run_id,
        step="human_review",
        decision="pending",
        reasoning=reason,
    )
    session.commit()
    return status


def _claim_email(session: Session, email: EmailEnvelope, key: str) -> EmailProcessing | None:
    existing = session.scalar(
        select(EmailProcessing).where(EmailProcessing.idempotency_key == key)
    )
    if existing is not None:
        return None
    processing = EmailProcessing(idempotency_key=key, status="processing")
    session.add(processing)
    try:
        session.commit()
        return processing
    except IntegrityError:
        session.rollback()
        return None


def _process_email(
    email: EmailEnvelope,
    *,
    session: Session,
    llm: LLMAdapter,
    settings: Settings,
    registry: ToolRegistry,
    rate_limiter: RateLimiter,
    sleeper: Callable[[float], None],
    run_id: int,
) -> dict[str, int | bool]:
    key = _email_key(email)
    processing = _claim_email(session, email, key)
    if processing is None:
        return {"duplicate": True, "quarantined": False, "clarification": False,
                "processed": False, "executed": 0, "approvals": 0, "failed": 0, "dead": 0}
    try:
        prepared = prepare_email_for_planner(
            email.body,
            message_id=key,
            subject=email.subject,
            session=session,
            run_id=run_id,
        )
    except QuarantinedEmailError:
        processing.status = "quarantined"
        session.commit()
        return {"duplicate": False, "quarantined": True, "clarification": False,
                "processed": False, "executed": 0, "approvals": 0, "failed": 0, "dead": 0}

    try:
        plan, llm_attempts = _json_with_retries(
            llm,
            _make_prompt(prepared.prompt),
            attempts=settings.llm_json_retry_attempts,
            registry=registry,
            settings=settings,
            idempotency_key=key,
            subject=email.subject,
        )
    except Exception as exc:
        _record_dead_letter(
            session,
            processing=processing,
            operation="llm_json",
            attempts=settings.llm_json_retry_attempts,
            error=exc,
            run_id=run_id,
        )
        return {"duplicate": False, "quarantined": False, "clarification": False,
                "processed": False, "executed": 0, "approvals": 0, "failed": 1, "dead": 1}
    plan = _guard_ambiguous_numeric_date(plan, email)

    processing.category = plan.category
    processing.title = redact_pii(plan.title).text
    processing.date = plan.date.isoformat() if plan.date else None
    processing.course = redact_pii(plan.course or "").text or None
    processing.priority = plan.priority
    processing.confidence = plan.confidence
    processing.result_json = json.dumps(redact_for_log(plan.model_dump(mode="json")), sort_keys=True)
    fingerprint = _notice_fingerprint(plan)
    if fingerprint:
        existing_notice = session.scalar(
            select(EmailProcessing).where(
                EmailProcessing.notice_fingerprint == fingerprint,
                EmailProcessing.id != processing.id,
            )
        )
        if existing_notice is not None:
            processing.status = "duplicate"
            record_event(
                session,
                event_type="email.duplicate_notice",
                actor="agent",
                details={
                    "processing_id": processing.id,
                    "duplicate_of": existing_notice.id,
                    "category": plan.category,
                    "date": plan.date.isoformat() if plan.date else None,
                },
                run_id=run_id,
                step="duplicate_notice",
                decision="duplicate",
            )
            session.commit()
            return {"duplicate": True, "quarantined": False, "clarification": False,
                    "processed": False, "executed": 0, "approvals": 0, "failed": 0, "dead": 0}
    processing.notice_fingerprint = fingerprint
    record_event(
        session,
        event_type="email.classified",
        actor="agent",
        details={
            "processing_id": processing.id,
            "category": plan.category,
            "title": plan.title,
            "date": plan.date.isoformat() if plan.date else None,
            "course": plan.course,
            "priority": plan.priority,
            "confidence": plan.confidence,
            "llm_attempts": llm_attempts,
        },
        run_id=run_id,
        step="classification",
        decision=plan.category,
        reasoning=f"Confidence {plan.confidence:.2f}; extracted {plan.title}",
    )
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        if fingerprint:
            current = session.scalar(
                select(EmailProcessing).where(EmailProcessing.idempotency_key == key)
            )
            duplicate = session.scalar(
                select(EmailProcessing).where(
                    EmailProcessing.notice_fingerprint == fingerprint,
                    EmailProcessing.idempotency_key != key,
                )
            )
            if current is not None and duplicate is not None:
                current.status = "duplicate"
                record_event(
                    session,
                    event_type="email.duplicate_notice",
                    actor="agent",
                    details={
                        "processing_id": current.id,
                        "duplicate_of": duplicate.id,
                        "category": plan.category,
                        "date": plan.date.isoformat() if plan.date else None,
                    },
                    run_id=run_id,
                    step="duplicate_notice",
                    decision="duplicate",
                )
                session.commit()
                return {"duplicate": True, "quarantined": False, "clarification": False,
                        "processed": False, "executed": 0, "approvals": 0, "failed": 0, "dead": 0}
        raise

    routed_status = _route_for_review(
        session,
        processing=processing,
        email=email,
        plan=plan,
        confidence_threshold=settings.llm_confidence_threshold,
        run_id=run_id,
    )
    if routed_status == "needs_clarification":
        return {"duplicate": False, "quarantined": False, "clarification": True,
                "processed": False, "executed": 0, "approvals": 0, "failed": 0, "dead": 0}
    proposals = plan.tool_calls

    executed = 0
    approvals = 0
    for proposal in proposals:
        last_error: Exception | None = None
        result: dict[str, Any] | None = None
        for attempt in range(1, settings.agent_retry_attempts + 1):
            try:
                result = checkpoint(
                    "email_processor",
                    proposal.tool_name,
                    proposal.args,
                    reasoning=proposal.reasoning,
                    run_id=run_id,
                    session=session,
                    settings=settings,
                    registry=registry,
                    rate_limiter=rate_limiter,
                )
                if result["status"] in {"executed", "needs_approval"}:
                    break
                last_error = PermissionError(
                    str(result.get("reason", f"Tool status: {result['status']}"))
                )
                break
            except Exception as exc:
                last_error = exc
                if attempt < settings.agent_retry_attempts:
                    sleeper(settings.agent_retry_backoff_seconds * (2 ** (attempt - 1)))

        if last_error is not None:
            _record_dead_letter(
                session,
                processing=processing,
                operation=proposal.tool_name,
                attempts=attempt if isinstance(last_error, Exception) else settings.agent_retry_attempts,
                error=last_error,
                run_id=run_id,
            )
            return {"duplicate": False, "quarantined": False, "clarification": False,
                    "processed": False, "executed": executed, "approvals": approvals,
                    "failed": 1, "dead": 1}
        if result is not None and result["status"] == "executed":
            executed += 1
        elif result is not None and result["status"] == "needs_approval":
            approvals += 1

    processing.status = "completed"
    processing.result_json = json.dumps(
        redact_for_log(
            {
                **plan.model_dump(mode="json"),
                "execution": {
                    "actions_executed": executed,
                    "approvals_requested": approvals,
                },
            }
        ),
        sort_keys=True,
    )
    session.commit()
    return {"duplicate": False, "quarantined": False, "clarification": False,
            "processed": True, "executed": executed, "approvals": approvals, "failed": 0, "dead": 0}


def run_agent(
    *,
    llm: LLMAdapter | None = None,
    email_reader: EmailReader | None = None,
    session: Session | None = None,
    settings: Settings | None = None,
    registry: ToolRegistry | None = None,
    rate_limiter: RateLimiter | None = None,
    sleeper: Callable[[float], None] = time.sleep,
) -> AgentRunSummary:
    """Fetch inbox messages, shield them, plan actions, and execute via checkpoint."""
    settings = settings or get_settings()
    registry = registry or build_registry(settings)
    rate_limiter = rate_limiter or RateLimiter(
        settings.tool_rate_limit_count,
        settings.tool_rate_limit_window_seconds,
    )
    if llm is None:
        if settings.llm_provider != "mock":
            raise ValueError(f"LLM provider '{settings.llm_provider}' is not configured for the agent loop")
        llm = MockLLM(
            timezone_name=settings.email_timezone,
            spreadsheet_id=settings.spreadsheet_id,
            notification_recipient=settings.default_notification_recipient,
        )
    email_reader = email_reader or build_email_reader(settings)
    owns_session = session is None
    db = session or SessionLocal()
    Base.metadata.create_all(bind=db.get_bind())
    ensure_audit_immutability(db.get_bind())
    run = Run(status="started", summary="Email processing run")
    db.add(run)
    db.commit()
    summary = AgentRunSummary(run_id=run.id)
    try:
        emails = email_reader.fetch_new_emails()
        summary.fetched = len(emails)
        for email in emails:
            counts = _process_email(
                email,
                session=db,
                llm=llm,
                settings=settings,
                registry=registry,
                rate_limiter=rate_limiter,
                sleeper=sleeper,
                run_id=run.id,
            )
            summary.duplicates += int(counts["duplicate"])
            summary.quarantined += int(counts["quarantined"])
            summary.needs_clarification += int(counts["clarification"])
            summary.processed += int(counts["processed"])
            summary.actions_executed += int(counts["executed"])
            summary.approvals_requested += int(counts["approvals"])
            summary.failed += int(counts["failed"])
            summary.dead_lettered += int(counts["dead"])
        pending_approvals = db.scalar(
            select(func.count())
            .select_from(Approval)
            .join(Action, Approval.action_id == Action.id)
            .where(Action.run_id == run.id, Approval.status == "pending")
        )
        run.status = "awaiting_approval" if pending_approvals else "completed"
        run.completed_at = datetime.now(timezone.utc)
        run.summary = json.dumps(asdict(summary), sort_keys=True)
        record_event(
            db,
            event_type="agent.run_waiting_approval" if pending_approvals else "agent.run_completed",
            actor="agent",
            details=asdict(summary),
            run_id=run.id,
            step="run_complete",
            decision=run.status,
        )
        db.commit()
        return summary
    except Exception as exc:
        db.rollback()
        run.status = "failed"
        run.completed_at = datetime.now(timezone.utc)
        run.summary = redact_pii(f"Inbox fetch/agent run failed: {type(exc).__name__}").text
        record_event(
            db,
            event_type="agent.run_failed",
            actor="agent",
            details={"run_id": run.id, "error_type": type(exc).__name__},
            run_id=run.id,
            step="run_failed",
            decision="failed",
            reasoning=type(exc).__name__,
        )
        db.commit()
        raise
    finally:
        if owns_session:
            db.close()
