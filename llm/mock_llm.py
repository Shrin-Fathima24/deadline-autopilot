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
_REFERENCE_DATE = re.compile(
    r"\b(?:today|reference date(?:\s+for\s+this\s+notice)?|current date)\s*(?:is|:)\s*"
    r"(?:(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s*)?"
    r"(January|February|March|April|May|June|July|August|September|October|November|December)"
    r"\s+(\d{1,2}),?\s+(\d{4})\b",
    re.IGNORECASE,
)
_RELATIVE_DAYS = re.compile(
    r"\b(?:in|within)\s+(\d+)\s+(?:calendar\s+)?days?\b"
    r"|\b(\d+)\s+days?\s+(?:from|after)\s+(?:today|now|the reference date)\b",
    re.IGNORECASE,
)
_NEXT_WEEKDAY = re.compile(
    r"\bnext\s+(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b",
    re.IGNORECASE,
)
_RELATIVE_DATE_TERMS = re.compile(
    r"\b(?:in|within)\s+\d+\s+(?:calendar\s+)?days?\b"
    r"|\b\d+\s+days?\s+(?:from|after)\s+(?:today|now|the reference date)\b"
    r"|\bnext\s+(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b",
    re.IGNORECASE,
)
_MULTI_DEADLINE_LINE = re.compile(
    r"(?im)^\s*[-*]?\s*(?P<course>[A-Z]{2,5}\s?\d{3,4})\s+"
    r"(?P<title>.+?)\s+(?:is\s+)?due\s+"
    r"(?P<date>.+?)\s+at\s+"
    r"(?P<time>\d{1,2}(?::\d{2})?\s*(?:AM|PM))\s*\.?\s*$"
)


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

        multiple_deadlines = self._extract_multiple_deadlines(content)
        if len(multiple_deadlines) > 1:
            first = multiple_deadlines[0]
            priority = "high" if re.search(r"\b(urgent|critical|final)\b", content, re.I) else "medium"
            tool_calls = []
            for deadline_title, deadline_course, start in multiple_deadlines:
                tool_calls.extend(
                    self._deadline_tool_calls(
                        deadline_title=deadline_title,
                        course=deadline_course,
                        start=start,
                        priority=priority,
                        description=content,
                    )
                )
            tool_calls.append(self._processed_proposal(message_id, subject))
            return self._json(
                category="deadline",
                title=first[0],
                date=first[2],
                course=first[1],
                priority=priority,
                confidence=0.93,
                tool_calls=tool_calls,
            )

        parsed_date = self._extract_date(content)
        if parsed_date is None:
            if _RELATIVE_DATE_TERMS.search(content):
                return self._json(
                    category="needs_clarification",
                    title=title,
                    date=None,
                    course=course,
                    priority="medium",
                    confidence=0.35,
                    tool_calls=[],
                )
            return self._json(
                category="irrelevant",
                title=title,
                date=None,
                course=course,
                priority="low",
                confidence=0.9,
                tool_calls=[self._processed_proposal(message_id, subject)],
            )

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
        tool_calls = self._deadline_tool_calls(
            deadline_title=title,
            course=course,
            start=start,
            priority=priority,
            description=content,
            category=category,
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

    def _deadline_tool_calls(
        self,
        *,
        deadline_title: str,
        course: str | None,
        start: datetime,
        priority: str,
        description: str,
        category: str = "deadline",
    ) -> list[dict[str, object]]:
        end = start + timedelta(minutes=15)
        calls: list[dict[str, object]] = [
            {
                "tool_name": "create_calendar_event",
                "args": {
                    "title": deadline_title,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "description": description[:1000],
                },
                "reasoning": f"Record the {category} on its stated date.",
            },
            {
                "tool_name": "append_sheet_row",
                "args": {
                    "spreadsheet_id": self.spreadsheet_id,
                    "values": [deadline_title, start.isoformat(), course or "", priority],
                },
                "reasoning": "Add the notice to the student's deadline tracking sheet.",
            },
        ]
        if self.notification_recipient:
            calls.append(
                {
                    "tool_name": "send_notification",
                    "args": {
                        "channel": "email",
                        "recipient": self.notification_recipient,
                        "subject": f"Reminder: {deadline_title}",
                        "message": f"{deadline_title} is scheduled for {start.isoformat()}.",
                    },
                    "reasoning": "Prepare a reminder; sending requires human approval.",
                }
            )
        return calls

    def _extract_multiple_deadlines(
        self,
        content: str,
    ) -> list[tuple[str, str, datetime]]:
        extracted = []
        timezone = ZoneInfo(self.timezone_name)
        for match in _MULTI_DEADLINE_LINE.finditer(content):
            date_match = _MONTH_DATE.search(match.group("date"))
            time_match = _TIME.search(match.group("time"))
            if date_match is None or time_match is None:
                continue
            parsed_date = self._parse_month_date(date_match)
            course_match = _COURSE.search(match.group("course"))
            course = (
                f"{course_match.group(1).upper()} {course_match.group(2)}"
                if course_match
                else match.group("course").upper()
            )
            deadline_title = f"{course} {match.group('title').strip(' .-')}"
            start = datetime.combine(
                parsed_date.date(),
                self._parse_time(time_match),
                tzinfo=timezone,
            )
            extracted.append((deadline_title, course, start))
        return extracted

    def _extract_date(self, content: str) -> datetime | None:
        reference_match = _REFERENCE_DATE.search(content)
        if reference_match is not None:
            reference_date = self._parse_month_date(reference_match)
            relative_match = _RELATIVE_DAYS.search(content)
            if relative_match is not None:
                offset = int(relative_match.group(1) or relative_match.group(2))
                return reference_date + timedelta(days=offset)

            weekday_match = _NEXT_WEEKDAY.search(content)
            if weekday_match is not None:
                weekdays = (
                    "monday", "tuesday", "wednesday", "thursday",
                    "friday", "saturday", "sunday",
                )
                target_weekday = weekdays.index(weekday_match.group(1).casefold())
                days_ahead = (target_weekday - reference_date.weekday()) % 7
                return reference_date + timedelta(days=days_ahead + 7)

        date_match = _MONTH_DATE.search(content)
        if date_match is not None:
            return self._parse_month_date(date_match)
        return None

    @staticmethod
    def _parse_month_date(match: re.Match[str]) -> datetime:
        month = datetime.strptime(match.group(1), "%B").month
        return datetime(int(match.group(3)), month, int(match.group(2)))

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
