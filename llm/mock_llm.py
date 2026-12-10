"""Deterministic offline LLM adapter for tests and sample-email demos."""

import json
import re
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from agent.schemas import EmailPlan


_MONTH_DATE = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|October|November|December)"
    r"\s+(\d{1,2}),?\s+(\d{4})\b",
    re.IGNORECASE,
)
_NUMERIC_DATE = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b")
_TIME = re.compile(r"\b(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(AM|PM)\b", re.IGNORECASE)
_COURSE = re.compile(r"\b([A-Z]{2,5})\s?(\d{3,4})\b", re.IGNORECASE)
_EVENT_TERMS = re.compile(r"\b(showcase|event|conference|ceremony|festival|workshop|concert)\b", re.I)
_ACTION_TERMS = re.compile(r"\b(due|deadline|submit|submission|assignment|report|problem set|proposal)\b", re.I)


class MockLLM:
    """Extract consistent structured results without network access."""

    def __init__(
        self,
        *,
        timezone_name: str = "America/New_York",
        spreadsheet_id: str = "demo-spreadsheet",
        notification_recipient: str | None = None,
        responses: list[str] | None = None,
    ) -> None:
        self.timezone_name = timezone_name
        self.spreadsheet_id = spreadsheet_id
        self.notification_recipient = notification_recipient
        self.responses = list(responses or [])
        self.calls = 0

    def generate_json(self, prompt: str) -> str:
        """Return queued test responses or deterministic extraction for the prompt."""
        self.calls += 1
        if self.responses:
            return self.responses.pop(0)
        subject, body = self._extract_email(prompt)
        return self.generate_json_for_email(
            body,
            subject=subject,
            message_id="mock-message",
        )

    @staticmethod
    def _extract_email(prompt: str) -> tuple[str, str]:
        match = re.search(
            r"<untrusted_email_data_[a-f0-9]+>\s*(.*?)\s*</untrusted_email_data_[a-f0-9]+>",
            prompt,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if not match:
            raise ValueError("MockLLM prompt did not contain delimited email data")
        content = match.group(1).strip()
        if content.lower().startswith("subject:"):
            subject, separator, body = content.partition("\n\n")
            return subject.split(":", 1)[1].strip(), body if separator else ""
        return "", content

    def generate_json_for_email(
        self,
        body: str,
        *,
        subject: str = "",
        message_id: str = "mock-message",
    ) -> str:
        """Build a reproducible plan from a synthetic or test email."""
        content = f"{subject}\n{body}".strip()
        title = self._title(subject, content)
        course_match = _COURSE.search(content)
        course = (
            f"{course_match.group(1).upper()} {course_match.group(2)}"
            if course_match
            else None
        )

        if _NUMERIC_DATE.search(content):
            return self._json(
                category="needs_clarification",
                title=title,
                date=None,
                course=course,
                priority="medium",
                confidence=0.25,
                tool_calls=[],
            )

        date_match = _MONTH_DATE.search(content)
        if not date_match:
            return self._json(
                category="irrelevant",
                title=title,
                date=None,
                course=course,
                priority="low",
                confidence=0.9,
                tool_calls=[self._processed_proposal(message_id, subject)],
            )

        month = datetime.strptime(date_match.group(1), "%B").month
        day = int(date_match.group(2))
        year = int(date_match.group(3))
        parsed_date = datetime(year, month, day)
        event = bool(_EVENT_TERMS.search(content)) and not bool(_ACTION_TERMS.search(content))
        time_matches = list(_TIME.finditer(content))
        if event and len(time_matches) < 2:
            return self._json(
                category="needs_clarification",
                title=title,
                date=None,
                course=course,
                priority="medium",
                confidence=0.4,
                tool_calls=[],
            )

        tz = ZoneInfo(self.timezone_name)
        if time_matches:
            start_time = self._parse_time(time_matches[0])
        elif not event:
            # A due date with no explicit time is kept as a low-confidence review item.
            return self._json(
                category="needs_clarification",
                title=title,
                date=None,
                course=course,
                priority="medium",
                confidence=0.4,
                tool_calls=[],
            )
        else:
            start_time = time(9, 0)
        start = datetime.combine(parsed_date.date(), start_time, tzinfo=tz)
        if event and len(time_matches) > 1:
            end_time = self._parse_time(time_matches[1])
            end = datetime.combine(parsed_date.date(), end_time, tzinfo=tz)
            if end <= start:
                return self._json(
                    category="needs_clarification",
                    title=title,
                    date=None,
                    course=course,
                    priority="medium",
                    confidence=0.4,
                    tool_calls=[],
                )
        else:
            end = start + timedelta(minutes=15)

        category = "event" if event else "deadline"
        priority = "high" if re.search(r"\b(urgent|critical|final)\b", content, re.I) else "medium"
        tool_calls = [
            {
                "tool_name": "create_calendar_event",
                "args": {
                    "title": title,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "description": content[:1000],
                },
                "reasoning": f"Record the {category} on its clearly stated date.",
            },
            {
                "tool_name": "append_sheet_row",
                "args": {
                    "spreadsheet_id": self.spreadsheet_id,
                    "values": [title, start.isoformat(), course or "", priority],
                },
                "reasoning": "Add the notice to the student's deadline tracking sheet.",
            },
        ]
        if self.notification_recipient:
            tool_calls.append(
                {
                    "tool_name": "send_notification",
                    "args": {
                        "channel": "email",
                        "recipient": self.notification_recipient,
                        "subject": f"Reminder: {title}",
                        "message": f"{title} is scheduled for {start.isoformat()}.",
                    },
                    "reasoning": "Prepare a reminder for the configured recipient; sending requires approval.",
                }
            )
        tool_calls.append(self._processed_proposal(message_id, subject))
        return self._json(
            category=category,
            title=title,
            date=start,
            course=course,
            priority=priority,
            confidence=0.96,
            tool_calls=tool_calls,
        )

    @staticmethod
    def _parse_time(match: re.Match[str]) -> time:
        hour = int(match.group(1))
        minute = int(match.group(2) or 0)
        meridiem = match.group(3).upper()
        if hour < 1 or hour > 12 or minute > 59:
            raise ValueError("invalid clock time")
        hour = hour % 12 + (12 if meridiem == "PM" else 0)
        return time(hour, minute)

    @staticmethod
    def _title(subject: str, content: str) -> str:
        title = re.sub(r"(?i)^\s*(?:re:\s*)+", "", subject).strip()
        title = re.sub(r"(?i)\s+(?:due|deadline)(?:\s+.*)?$", "", title).strip()
        title = re.sub(r"^\[[^\]]+\]\s*", "", title).strip()
        if not title:
            match = re.search(r"(?i)(?:the\s+)?(.{3,100}?)\s+is due\b", content)
            title = match.group(1).strip(" .") if match else "College notice"
        return title[:200]

    @staticmethod
    def _processed_proposal(message_id: str, subject: str) -> dict[str, object]:
        return {
            "tool_name": "mark_email_processed",
            "args": {"message_id": message_id, "subject": subject[:500]},
            "reasoning": "Record this message as processed without changing Gmail state.",
        }

    @staticmethod
    def _json(**values: object) -> str:
        return json.dumps(values, default=lambda value: value.isoformat())
