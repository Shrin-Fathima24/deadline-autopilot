"""Local JSON and live service implementations used by tool definitions."""

import json
import os
import smtplib
import tempfile
import threading
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
from pydantic import BaseModel

from app.config import Settings
from tools.google_auth import (
    CALENDAR_EVENTS_SCOPE,
    SHEETS_SCOPE as GOOGLE_SHEETS_SCOPE,
    load_google_credentials,
)
from tools.schemas import (
    AppendSheetRowArgs,
    CalendarEventArgs,
    CreateSpreadsheetArgs,
    MarkEmailProcessedArgs,
    NotificationArgs,
)

_mock_write_lock = threading.Lock()


class MockToolBackend:
    """Persist tool effects as append-only JSON arrays without network access."""

    def __init__(self, data_dir: str) -> None:
        self.data_dir = Path(data_dir)

    def _append(self, file_name: str, record: dict[str, object]) -> dict[str, object]:
        with _mock_write_lock:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            path = self.data_dir / file_name
            records: list[dict[str, Any]] = []
            if path.exists():
                contents = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(contents, list):
                    raise ValueError(f"Mock data file must contain a JSON list: {path}")
                records = contents
            records.append(record)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.data_dir,
                delete=False,
                suffix=".tmp",
            ) as temporary:
                json.dump(records, temporary, ensure_ascii=False, indent=2)
                temporary.write("\n")
                temp_path = Path(temporary.name)
            os.replace(temp_path, path)
            return {"stored": True, "record_number": len(records)}

    @staticmethod
    def _payload(args: BaseModel) -> dict[str, object]:
        return args.model_dump(mode="json")

    def create_calendar_event(self, args: BaseModel) -> dict[str, object]:
        return self._append("calendar_events.json", self._payload(args))

    def append_sheet_row(self, args: BaseModel) -> dict[str, object]:
        return self._append("sheet_rows.json", self._payload(args))

    def create_spreadsheet(self, args: BaseModel) -> dict[str, object]:
        title = CreateSpreadsheetArgs.model_validate(args.model_dump()).title
        result = {
            "spreadsheet_id": f"mock-{uuid4().hex}",
            "title": title,
        }
        self._append("spreadsheets.json", result)
        return result

    def send_notification(self, args: BaseModel) -> dict[str, object]:
        return self._append("notifications.json", self._payload(args))

    def mark_email_processed(self, args: BaseModel) -> dict[str, object]:
        payload = self._payload(args)
        payload["processed_at"] = datetime.now(timezone.utc).isoformat()
        return self._append("processed_emails.json", payload)


class GoogleToolBackend:
    """Execute calendar/sheet calls with Google APIs and notifications via Telegram/SMTP.

    Gmail remains read-only. Processed-email markers are stored in a configured
    Google Sheet instead of modifying Gmail labels or message state.
    """

    CALENDAR_SCOPE = CALENDAR_EVENTS_SCOPE
    SHEETS_SCOPE = GOOGLE_SHEETS_SCOPE

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _google_service(self, service_name: str, version: str, scope: str):
        from googleapiclient.discovery import build

        credentials = load_google_credentials(
            self.settings.google_oauth_token_path,
            [scope],
        )
        return build(service_name, version, credentials=credentials, cache_discovery=False)

    def create_calendar_event(self, args: BaseModel) -> dict[str, object]:
        event_args = CalendarEventArgs.model_validate(args.model_dump())
        service = self._google_service("calendar", "v3", self.CALENDAR_SCOPE)
        event = {
            "summary": event_args.title,
            "description": event_args.description,
            "start": {"dateTime": event_args.start.isoformat()},
            "end": {"dateTime": event_args.end.isoformat()},
        }
        created = (
            service.events()
            .insert(calendarId=self.settings.google_calendar_id, body=event)
            .execute()
        )
        return {"event_id": created["id"], "html_link": created.get("htmlLink", "")}

    def append_sheet_row(self, args: BaseModel) -> dict[str, object]:
        row_args = AppendSheetRowArgs.model_validate(args.model_dump())
        if row_args.spreadsheet_id not in self.settings.google_allowed_spreadsheet_ids:
            raise PermissionError("Spreadsheet ID is not in the configured allowlist")
        service = self._google_service("sheets", "v4", self.SHEETS_SCOPE)
        result = (
            service.spreadsheets()
            .values()
            .append(
                spreadsheetId=row_args.spreadsheet_id,
                range=row_args.range_name,
                valueInputOption="USER_ENTERED",
                insertDataOption="INSERT_ROWS",
                body={"values": [row_args.values]},
            )
            .execute()
        )
        return {"updated_range": result.get("updates", {}).get("updatedRange", "")}

    def create_spreadsheet(self, args: BaseModel) -> dict[str, object]:
        requested_title = CreateSpreadsheetArgs.model_validate(args.model_dump()).title
        service = self._google_service("sheets", "v4", self.SHEETS_SCOPE)
        created = (
            service.spreadsheets()
            .create(body={"properties": {"title": requested_title}})
            .execute()
        )
        spreadsheet_id = created.get("spreadsheetId")
        if not isinstance(spreadsheet_id, str) or not spreadsheet_id:
            raise RuntimeError("Google Sheets did not return a spreadsheet ID")
        properties = created.get("properties")
        created_title = properties.get("title") if isinstance(properties, dict) else None
        return {
            "spreadsheet_id": spreadsheet_id,
            "title": created_title if isinstance(created_title, str) else requested_title,
            "url": created.get("spreadsheetUrl", ""),
        }

    def send_notification(self, args: BaseModel) -> dict[str, object]:
        notification = NotificationArgs.model_validate(args.model_dump())
        if notification.channel == "telegram":
            if not self.settings.telegram_bot_token or not self.settings.telegram_chat_id:
                raise RuntimeError("Telegram bot token and chat ID must be configured")
            response = httpx.post(
                f"https://api.telegram.org/bot{self.settings.telegram_bot_token}/sendMessage",
                json={
                    "chat_id": notification.recipient or self.settings.telegram_chat_id,
                    "text": notification.message,
                },
                timeout=15,
            )
            response.raise_for_status()
            return {"channel": "telegram", "delivered": True}

        if not self.settings.smtp_host or not self.settings.notification_from_email:
            raise RuntimeError("SMTP host and sender email must be configured")
        message = EmailMessage()
        message["From"] = self.settings.notification_from_email
        message["To"] = notification.recipient
        message["Subject"] = notification.subject
        message.set_content(notification.message)
        with smtplib.SMTP(self.settings.smtp_host, self.settings.smtp_port, timeout=15) as client:
            client.starttls()
            if self.settings.smtp_username:
                client.login(self.settings.smtp_username, self.settings.smtp_password or "")
            client.send_message(message)
        return {"channel": "email", "delivered": True}

    def mark_email_processed(self, args: BaseModel) -> dict[str, object]:
        marker = MarkEmailProcessedArgs.model_validate(args.model_dump())
        if not self.settings.google_processed_sheet_id:
            raise RuntimeError("Google processed-email spreadsheet ID must be configured")
        if self.settings.google_processed_sheet_id not in self.settings.google_allowed_spreadsheet_ids:
            raise PermissionError("Processed-email spreadsheet ID is not in the configured allowlist")
        service = self._google_service("sheets", "v4", self.SHEETS_SCOPE)
        result = (
            service.spreadsheets()
            .values()
            .append(
                spreadsheetId=self.settings.google_processed_sheet_id,
                range=self.settings.google_processed_sheet_range,
                valueInputOption="RAW",
                insertDataOption="INSERT_ROWS",
                body={
                    "values": [[
                        marker.message_id,
                        marker.subject,
                        datetime.now(timezone.utc).isoformat(),
                    ]]
                },
            )
            .execute()
        )
        return {"updated_range": result.get("updates", {}).get("updatedRange", "")}
