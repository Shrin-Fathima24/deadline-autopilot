"""Tests for local Google OAuth setup and scope validation."""

import json

import pytest

from app.config import Settings
from tools.backends import GoogleToolBackend
from tools.email_reader import GoogleEmailReader
from tools.google_auth import (
    CALENDAR_EVENTS_SCOPE,
    GMAIL_READONLY_SCOPE,
    GOOGLE_SCOPES,
    SHEETS_SCOPE,
    authenticate_google,
    load_google_credentials,
)
from tools.schemas import CreateSpreadsheetArgs


def test_oauth_uses_only_the_required_google_scopes():
    assert GOOGLE_SCOPES == (
        GMAIL_READONLY_SCOPE,
        CALENDAR_EVENTS_SCOPE,
        SHEETS_SCOPE,
    )
    assert GMAIL_READONLY_SCOPE.endswith("/gmail.readonly")
    assert CALENDAR_EVENTS_SCOPE.endswith("/calendar.events")
    assert SHEETS_SCOPE.endswith("/spreadsheets")
    assert GoogleEmailReader.SCOPE == GMAIL_READONLY_SCOPE
    assert GoogleToolBackend.CALENDAR_SCOPE == CALENDAR_EVENTS_SCOPE
    assert GoogleToolBackend.SHEETS_SCOPE == SHEETS_SCOPE


def test_google_clients_request_their_individual_scopes(tmp_path, monkeypatch):
    settings = Settings(
        _env_file=None,
        database_url="sqlite://",
        mock_mode=False,
        dry_run=False,
        google_oauth_token_path=str(tmp_path / "google-token.json"),
    )
    calls = []
    credentials = object()

    def fake_credentials(path, scopes):
        calls.append((path, scopes))
        return credentials

    class Messages:
        def list(self, **kwargs):
            return self

        @staticmethod
        def execute():
            return {"messages": []}

    class Users:
        @staticmethod
        def messages():
            return Messages()

    class GmailService:
        @staticmethod
        def users():
            return Users()

    monkeypatch.setattr("tools.email_reader.load_google_credentials", fake_credentials)
    monkeypatch.setattr("googleapiclient.discovery.build", lambda *args, **kwargs: GmailService())
    emails = GoogleEmailReader(settings).fetch_new_emails()
    assert emails == []
    assert calls[-1] == (settings.google_oauth_token_path, [GMAIL_READONLY_SCOPE])

    monkeypatch.setattr("tools.backends.load_google_credentials", fake_credentials)
    monkeypatch.setattr("googleapiclient.discovery.build", lambda *args, **kwargs: "service")
    backend = GoogleToolBackend(settings)
    assert backend._google_service("calendar", "v3", backend.CALENDAR_SCOPE) == "service"
    assert calls[-1] == (settings.google_oauth_token_path, [CALENDAR_EVENTS_SCOPE])
    assert backend._google_service("sheets", "v4", backend.SHEETS_SCOPE) == "service"
    assert calls[-1] == (settings.google_oauth_token_path, [SHEETS_SCOPE])


def test_google_backend_creates_spreadsheet_with_requested_title(monkeypatch):
    settings = Settings(_env_file=None, mock_mode=False, dry_run=False)
    calls = {}

    class Request:
        @staticmethod
        def execute():
            return {
                "spreadsheetId": "synthetic-spreadsheet-id",
                "spreadsheetUrl": "https://docs.google.test/spreadsheets/d/synthetic-spreadsheet-id",
                "properties": {"title": "Deadline Autopilot Demo (Synthetic)"},
            }

    class Spreadsheets:
        def create(self, *, body):
            calls["body"] = body
            return Request()

    class Service:
        @staticmethod
        def spreadsheets():
            return Spreadsheets()

    backend = GoogleToolBackend(settings)
    monkeypatch.setattr(backend, "_google_service", lambda *args: Service())

    result = backend.create_spreadsheet(
        CreateSpreadsheetArgs(title="Deadline Autopilot Demo (Synthetic)")
    )

    assert calls["body"] == {
        "properties": {"title": "Deadline Autopilot Demo (Synthetic)"}
    }
    assert result["spreadsheet_id"] == "synthetic-spreadsheet-id"
    assert result["title"] == "Deadline Autopilot Demo (Synthetic)"


def test_load_google_credentials_checks_scopes_before_constructing_credentials(
    tmp_path, monkeypatch
):
    token_path = tmp_path / "google-token.json"
    token_path.write_text(json.dumps({"scopes": list(GOOGLE_SCOPES)}), encoding="utf-8")
    calls = {}

    class FakeCredentials:
        @classmethod
        def from_authorized_user_info(cls, info, scopes):
            calls["info"] = info
            calls["scopes"] = scopes
            return "credentials"

    monkeypatch.setattr("tools.google_auth.Credentials", FakeCredentials)

    credentials = load_google_credentials(token_path, [GMAIL_READONLY_SCOPE])

    assert credentials == "credentials"
    assert calls["scopes"] == [GMAIL_READONLY_SCOPE]


def test_load_google_credentials_builds_google_authorized_user_credentials(tmp_path):
    token_path = tmp_path / "google-token.json"
    token_path.write_text(
        json.dumps(
            {
                "token": "synthetic-access-token",
                "refresh_token": "synthetic-refresh-token",
                "token_uri": "https://oauth2.googleapis.com/token",
                "client_id": "synthetic-client-id",
                "client_secret": "synthetic-client-secret",
                "scopes": list(GOOGLE_SCOPES),
            }
        ),
        encoding="utf-8",
    )

    credentials = load_google_credentials(token_path, [GMAIL_READONLY_SCOPE])

    assert credentials.refresh_token == "synthetic-refresh-token"
    assert credentials.has_scopes([GMAIL_READONLY_SCOPE])


def test_load_google_credentials_requires_reauthorization_for_missing_scope(tmp_path):
    token_path = tmp_path / "google-token.json"
    token_path.write_text(
        json.dumps({"scopes": [GMAIL_READONLY_SCOPE]}),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="missing required scopes"):
        load_google_credentials(token_path, [CALENDAR_EVENTS_SCOPE])


def test_authentication_flow_saves_scoped_refresh_token_atomically(tmp_path):
    client_secrets = tmp_path / "client-secret.json"
    client_secrets.write_text("{}", encoding="utf-8")
    token_path = tmp_path / "secrets" / "google-token.json"
    calls = {}

    class FakeCredentials:
        refresh_token = "synthetic-refresh-token"
        scopes = GOOGLE_SCOPES
        granted_scopes = GOOGLE_SCOPES

        @staticmethod
        def to_json():
            return json.dumps({"refresh_token": "synthetic-refresh-token"})

    class FakeFlow:
        @classmethod
        def from_client_secrets_file(cls, path, scopes):
            calls["client_secrets"] = path
            calls["scopes"] = scopes
            return cls()

        def run_local_server(self, **kwargs):
            calls["flow_options"] = kwargs
            return FakeCredentials()

    saved_path = authenticate_google(
        client_secrets,
        token_path,
        flow_factory=FakeFlow,
    )

    saved = json.loads(token_path.read_text(encoding="utf-8"))
    assert saved_path == token_path
    assert saved["refresh_token"] == "synthetic-refresh-token"
    assert saved["scopes"] == list(GOOGLE_SCOPES)
    assert calls["scopes"] == list(GOOGLE_SCOPES)
    assert calls["flow_options"]["access_type"] == "offline"
    assert calls["flow_options"]["prompt"] == "consent"


def test_authentication_can_request_only_calendar_and_sheets_scopes(tmp_path):
    client_secrets = tmp_path / "client-secret.json"
    client_secrets.write_text("{}", encoding="utf-8")
    token_path = tmp_path / "google-token.json"
    requested_scopes = [CALENDAR_EVENTS_SCOPE, SHEETS_SCOPE]
    calls = {}

    class FakeCredentials:
        refresh_token = "synthetic-refresh-token"
        scopes = requested_scopes
        granted_scopes = requested_scopes

        @staticmethod
        def to_json():
            return json.dumps({"refresh_token": "synthetic-refresh-token"})

    class FakeFlow:
        @classmethod
        def from_client_secrets_file(cls, path, scopes):
            calls["scopes"] = scopes
            return cls()

        @staticmethod
        def run_local_server(**kwargs):
            return FakeCredentials()

    authenticate_google(
        client_secrets,
        token_path,
        scopes=requested_scopes,
        flow_factory=FakeFlow,
    )

    saved = json.loads(token_path.read_text(encoding="utf-8"))
    assert calls["scopes"] == requested_scopes
    assert saved["scopes"] == requested_scopes


def test_mock_mode_remains_the_default():
    settings = Settings(_env_file=None)

    assert settings.mock_mode is True
    assert settings.dry_run is True
