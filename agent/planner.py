"""Safety gate and prompt construction for email-to-plan processing."""

from dataclasses import dataclass

from sqlalchemy.orm import Session

from safety.pii import RedactionResult, redact_pii
from safety.shield import Classifier, ShieldResult, format_untrusted_email, quarantine_email, scan_email


class QuarantinedEmailError(ValueError):
    """Raised when an email is held out of planner processing."""

    def __init__(self, result: ShieldResult, quarantine_id: int) -> None:
        super().__init__(f"Email quarantined with status '{result.status}'")
        self.result = result
        self.quarantine_id = quarantine_id


@dataclass(frozen=True)
class PreparedEmail:
    """PII-redacted and delimited email prompt, with in-memory restoration tokens."""

    prompt: str
    redaction: RedactionResult


def prepare_email_for_planner(
    email_text: str,
    *,
    message_id: str,
    subject: str = "",
    session: Session | None = None,
    classifier: Classifier | None = None,
    run_id: int | None = None,
) -> PreparedEmail:
    """Quarantine non-safe email and prepare only redacted, untrusted data for an LLM."""
    scan_text = f"Subject: {subject}\n\n{email_text}" if subject else email_text
    result = scan_email(scan_text, classifier=classifier)
    if result.status != "safe":
        record = quarantine_email(
            message_id=message_id,
            subject=subject,
            email_text=email_text,
            result=result,
            session=session,
            run_id=run_id,
        )
        raise QuarantinedEmailError(result, record.id)

    combined = f"Subject: {subject}\n\n{email_text}" if subject else email_text
    redaction = redact_pii(combined)
    return PreparedEmail(
        prompt=format_untrusted_email(redaction.text),
        redaction=redaction,
    )
