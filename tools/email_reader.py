"""Read-only email inbox implementations for samples and Google Gmail."""

import base64
from dataclasses import dataclass
from email import message_from_bytes, policy
from pathlib import Path
from typing import Protocol

from app.config import Settings, get_settings


@dataclass(frozen=True)
class EmailEnvelope:
    """Normalized email content consumed by the agent."""

    message_id: str
    subject: str
    body: str
    sender: str = ""


class EmailReader(Protocol):
    """Read-only email source contract."""

    def fetch_new_emails(self) -> list[EmailEnvelope]:
        """Return available messages without changing provider-side state."""
        ...


def _decode_eml(raw: bytes, fallback_id: str) -> EmailEnvelope:
    message = message_from_bytes(raw, policy=policy.default)
    body = message.get_body(preferencelist=("plain", "html"))
    if body is not None:
        text = body.get_content()
    else:
        payload = message.get_payload(decode=True)
        text = payload.decode(message.get_content_charset() or "utf-8", errors="replace") if payload else ""
    return EmailEnvelope(
        message_id=str(message.get("Message-ID") or fallback_id),
        subject=str(message.get("Subject") or ""),
        body=str(text),
        sender=str(message.get("From") or ""),
    )


class MockEmailReader:
    """Read `.eml` samples or an explicit sequence of messages."""

    def __init__(
        self,
        emails: list[EmailEnvelope] | None = None,
        sample_dir: str | Path | None = None,
    ) -> None:
        self._emails = list(emails) if emails is not None else None
        self.sample_dir = Path(sample_dir or "data/sample_emails")

    def fetch_new_emails(self) -> list[EmailEnvelope]:
        if self._emails is not None:
            return list(self._emails)
        if not self.sample_dir.is_dir():
            raise FileNotFoundError(f"Sample email directory not found: {self.sample_dir}")
        return [
            _decode_eml(path.read_bytes(), path.name)
            for path in sorted(self.sample_dir.glob("*.eml"))
        ]


class GoogleEmailReader:
    """Fetch message bodies through Gmail's read-only API scope."""

    SCOPE = "https://www.googleapis.com/auth/gmail.readonly"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def fetch_new_emails(self) -> list[EmailEnvelope]:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        token_path = Path(self.settings.google_oauth_token_path)
        if not token_path.is_file():
            raise FileNotFoundError(f"Google OAuth token file not found: {token_path}")
        credentials = Credentials.from_authorized_user_file(str(token_path), scopes=[self.SCOPE])
        service = build("gmail", "v1", credentials=credentials, cache_discovery=False)
        listed = []
        page_token = None
        while True:
            page = (
                service.users()
                .messages()
                .list(
                    userId="me",
                    q=self.settings.gmail_query,
                    maxResults=100,
                    pageToken=page_token,
                )
                .execute()
            )
            listed.extend(page.get("messages", []))
            page_token = page.get("nextPageToken")
            if not page_token:
                break
        emails: list[EmailEnvelope] = []
        for item in listed:
            message = (
                service.users()
                .messages()
                .get(userId="me", id=item["id"], format="raw")
                .execute()
            )
            raw = base64.urlsafe_b64decode(message["raw"] + "===")
            emails.append(_decode_eml(raw, item["id"]))
        return emails


def build_email_reader(settings: Settings | None = None) -> EmailReader:
    """Select the local fixture reader or Gmail readonly reader from runtime settings."""
    settings = settings or get_settings()
    if settings.mock_mode or settings.dry_run:
        return MockEmailReader(sample_dir=settings.sample_email_dir)
    return GoogleEmailReader(settings)
