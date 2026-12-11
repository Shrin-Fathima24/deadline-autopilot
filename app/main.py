"""FastAPI application entry point."""

from contextlib import asynccontextmanager

import secrets

from fastapi import Body, Depends, FastAPI, Header, HTTPException
from sqlalchemy.orm import Session

from app import models  # noqa: F401 - register model metadata before create_all
from app.config import get_settings
from app.db import (
    Base,
    engine,
    ensure_approval_payload_integrity,
    ensure_audit_immutability,
    get_db,
)
from app.schemas import ApprovalDecisionRequest, ReviewResubmissionRequest
from safety.approvals import (
    ApprovalConflictError,
    ApprovalNotFoundError,
    decide_approval,
    list_pending_approvals,
)
from safety.reviews import (
    ReviewConflictError,
    ReviewNotFoundError,
    resubmit_review,
)
from app.scheduler import create_inbox_scheduler


@asynccontextmanager
async def lifespan(_: FastAPI):
    """Initialize storage and run the configured inbox poller for this process."""
    Base.metadata.create_all(bind=engine)
    ensure_approval_payload_integrity(engine)
    ensure_audit_immutability(engine)
    scheduler = create_inbox_scheduler(get_settings())
    scheduler.start()
    app.state.inbox_scheduler = scheduler
    try:
        yield
    finally:
        scheduler.shutdown(wait=True)


app = FastAPI(title=get_settings().app_name, lifespan=lifespan)


@app.get("/health")
def health() -> dict[str, str]:
    """Report that the API process is responsive."""
    return {"status": "ok"}


@app.get("/approvals/pending")
def pending_approvals(
    approval_token: str | None = Header(default=None, alias="X-Approval-Token"),
    session: Session = Depends(get_db),
) -> list[dict[str, object]]:
    """List pending actions without exposing their private execution payloads."""
    _require_approval_token(approval_token)
    return list_pending_approvals(session)


@app.post("/approvals/{approval_id}/approve")
def approve_action(
    approval_id: int,
    body: ApprovalDecisionRequest = Body(default=ApprovalDecisionRequest()),
    approval_token: str | None = Header(default=None, alias="X-Approval-Token"),
    session: Session = Depends(get_db),
) -> dict[str, object]:
    """Approve and execute one pending action through the checkpoint gateway."""
    _require_approval_token(approval_token)
    try:
        return decide_approval(
            session,
            approval_id,
            decision="approved",
            decision_note=body.decision_note,
            settings=get_settings(),
        )
    except ApprovalNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ApprovalConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Approved action execution failed") from exc


@app.post("/approvals/{approval_id}/reject")
def reject_action(
    approval_id: int,
    body: ApprovalDecisionRequest = Body(default=ApprovalDecisionRequest()),
    approval_token: str | None = Header(default=None, alias="X-Approval-Token"),
    session: Session = Depends(get_db),
) -> dict[str, object]:
    """Reject one pending action without invoking its tool."""
    _require_approval_token(approval_token)
    try:
        return decide_approval(
            session,
            approval_id,
            decision="rejected",
            decision_note=body.decision_note,
            settings=get_settings(),
        )
    except ApprovalNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ApprovalConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/reviews/{review_id}/resubmit")
def resubmit_clarification(
    review_id: int,
    body: ReviewResubmissionRequest,
    approval_token: str | None = Header(default=None, alias="X-Approval-Token"),
    session: Session = Depends(get_db),
) -> dict[str, object]:
    """Submit a corrected date and time through checkpoint-gated tools."""
    _require_approval_token(approval_token)
    try:
        return resubmit_review(
            session,
            review_id,
            body.corrected_at,
            settings=get_settings(),
        )
    except ReviewNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ReviewConflictError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail="Clarification resubmission failed; inspect the audit timeline.",
        ) from exc


def _require_approval_token(provided: str | None) -> None:
    expected = get_settings().approval_api_token
    if not expected:
        raise HTTPException(status_code=503, detail="Approval API is not configured")
    if not provided or not secrets.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Invalid approval token")
