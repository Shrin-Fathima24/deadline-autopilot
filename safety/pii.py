"""Detect and redact common student PII before model or audit boundaries."""

import re
from dataclasses import dataclass
from typing import Any


_PATTERNS = (
    (
        "AADHAAR",
        re.compile(r"(?<!\d)(?:\d{4}[- ]?){2}\d{4}(?!\d)"),
    ),
    (
        "STUDENT_ID",
        re.compile(
            r"(?i)(\bstudent\s*(?:id|number|#)\s*(?:is\s+|[:#-]\s*|\s+))"
            r"([A-Z0-9][A-Z0-9-]{3,19})"
        ),
    ),
    (
        "STUDENT_ID",
        re.compile(
            r"(?i)\b(?:STUDENT|STU)(?:[-_][A-Z0-9]{4,}|[0-9][A-Z0-9]{3,})\b"
            r"|\bS\d{6,}\b"
        ),
    ),
    (
        "EMAIL",
        re.compile(
            r"(?i)(?<![\w.+-])[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@"
            r"[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?"
            r"(?:\.[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?)+(?![\w-])"
        ),
    ),
    (
        "PHONE",
        re.compile(
            r"(?<!\w)(?:\+?\d{1,3}[\s.-]?)?"
            r"(?:\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}|\d{5}[\s.-]?\d{5})"
            r"(?!\w)"
        ),
    ),
)


@dataclass(frozen=True)
class RedactionResult:
    """Redacted text plus an in-memory-only mapping for approved restoration."""

    text: str
    replacements: dict[str, str]


def redact_pii(text: str) -> RedactionResult:
    """Replace Aadhaar-like IDs, contextual student IDs, email addresses, and phones."""
    replacements: dict[str, str] = {}
    counters: dict[str, int] = {}
    redacted = text

    for category, pattern in _PATTERNS:
        def replace(match: re.Match[str], category: str = category) -> str:
            counters[category] = counters.get(category, 0) + 1
            token = f"[REDACTED_{category}_{counters[category]}]"
            if category == "STUDENT_ID" and match.lastindex is not None and match.lastindex >= 2:
                replacements[token] = match.group(2)
                return f"{match.group(1)}{token}"
            replacements[token] = match.group(0)
            return token

        redacted = pattern.sub(replace, redacted)

    return RedactionResult(text=redacted, replacements=replacements)


def restore_pii(
    text: str,
    redaction: RedactionResult,
    *,
    approval_status: str,
) -> str:
    """Restore placeholders only for an action whose approval status is approved."""
    if approval_status != "approved":
        raise PermissionError("PII can only be restored for an approved action")
    restored = text
    for token, value in redaction.replacements.items():
        restored = restored.replace(token, value)
    return restored


def redact_for_log(value: Any) -> Any:
    """Recursively redact string values in structured audit or action data."""
    if isinstance(value, str):
        return redact_pii(value).text
    if isinstance(value, dict):
        return {key: redact_for_log(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_for_log(item) for item in value]
    return value
