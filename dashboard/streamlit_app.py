"""Streamlit dashboard for reviewing quarantined, PII-redacted email."""

import json
from typing import Any

from sqlalchemy import select

from app.db import SessionLocal
from app.models import QuarantinedEmail, ReviewItem


def load_quarantined_emails(limit: int = 100) -> list[dict[str, Any]]:
    """Return recent quarantine records with redacted content for dashboard display."""
    if limit < 1:
        raise ValueError("limit must be positive")
    with SessionLocal() as session:
        records = session.scalars(
            select(QuarantinedEmail)
            .order_by(QuarantinedEmail.created_at.desc(), QuarantinedEmail.id.desc())
            .limit(limit)
        )
        return [
            {
                "id": record.id,
                "message_id": record.message_id,
                "subject": record.subject,
                "status": record.status,
                "reasons": json.loads(record.reasons_json),
                "content": record.redacted_content,
                "created_at": record.created_at.isoformat(),
            }
            for record in records
        ]


def load_review_items(limit: int = 100) -> list[dict[str, Any]]:
    """Return pending clarification items with redacted content."""
    if limit < 1:
        raise ValueError("limit must be positive")
    with SessionLocal() as session:
        records = session.scalars(
            select(ReviewItem)
            .where(ReviewItem.status == "pending")
            .order_by(ReviewItem.created_at.desc(), ReviewItem.id.desc())
            .limit(limit)
        )
        return [
            {
                "id": record.id,
                "reason": record.reason,
                "content": record.redacted_content,
                "created_at": record.created_at.isoformat(),
            }
            for record in records
        ]


def main() -> None:
    """Render the quarantine review view."""
    import streamlit as st

    st.set_page_config(page_title="Deadline Autopilot")
    st.title("Deadline Autopilot")
    st.subheader("Needs clarification")
    st.caption("Ambiguous dates and low-confidence extractions are held for human review; no tools are called.")
    review_items = load_review_items()
    if review_items:
        for item in review_items:
            with st.expander(f"REVIEW | {item['reason']}"):
                st.caption(f"Queued: {item['created_at']}")
                st.code(item["content"])
    else:
        st.info("No emails currently need clarification.")

    st.subheader("Quarantined email")
    st.caption("Suspicious and blocked email is not sent to the planner. Displayed content is PII-redacted.")

    quarantined = load_quarantined_emails()
    if not quarantined:
        st.info("No email is currently quarantined.")
        return

    for email in quarantined:
        label = f"{email['status'].upper()} | {email['subject'] or email['message_id']}"
        with st.expander(label):
            st.caption(f"Received by shield: {email['created_at']}")
            for reason in email["reasons"]:
                st.warning(reason)
            st.code(email["content"])


if __name__ == "__main__":
    main()
