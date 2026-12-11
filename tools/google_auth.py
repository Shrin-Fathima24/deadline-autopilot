"""Shared Google OAuth scopes, local authorization, and token loading."""

import json
import os
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from google.oauth2.credentials import Credentials

GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
CALENDAR_EVENTS_SCOPE = "https://www.googleapis.com/auth/calendar.events"
SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
GOOGLE_SCOPES = (
    GMAIL_READONLY_SCOPE,
    CALENDAR_EVENTS_SCOPE,
    SHEETS_SCOPE,
)


def load_google_credentials(
    token_path: str | Path,
    required_scopes: Sequence[str],
) -> Credentials:
    """Load a user token only if its recorded OAuth grant includes required scopes."""
    path = Path(token_path)
    if not path.is_file():
        raise FileNotFoundError(
            f"Google OAuth token file not found: {path}. "
            "Run `python scripts/authenticate_google.py` to authorize."
        )
    try:
        token_info = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Google OAuth token file is not valid JSON: {path}. Reauthorize to replace it."
        ) from exc
    if not isinstance(token_info, dict):
        raise ValueError(f"Google OAuth token file must contain a JSON object: {path}")

    raw_scopes = (
        token_info.get("scopes")
        or token_info.get("granted_scopes")
        or token_info.get("scope")
        or ()
    )
    if isinstance(raw_scopes, str):
        granted_scopes = set(raw_scopes.split())
    elif isinstance(raw_scopes, (list, tuple)) and all(
        isinstance(scope, str) for scope in raw_scopes
    ):
        granted_scopes = set(raw_scopes)
    else:
        granted_scopes = set()

    scopes = list(dict.fromkeys(required_scopes))
    missing_scopes = sorted(set(scopes) - granted_scopes)
    if missing_scopes:
        raise ValueError(
            "Google OAuth token is missing required scopes: "
            f"{', '.join(missing_scopes)}. Run `python scripts/authenticate_google.py` "
            "to reauthorize with all configured scopes."
        )
    return Credentials.from_authorized_user_info(token_info, scopes=scopes)


def authenticate_google(
    client_secrets_path: str | Path,
    token_path: str | Path,
    *,
    scopes: Sequence[str] = GOOGLE_SCOPES,
    flow_factory: Any = None,
) -> Path:
    """Run a local installed-app OAuth flow and atomically store a private refresh token."""
    client_path = Path(client_secrets_path)
    if not client_path.is_file():
        raise FileNotFoundError(
            f"Google OAuth client secrets file not found: {client_path}. "
            "Download a Desktop app OAuth client JSON from Google Cloud Console."
        )
    requested_scopes = list(dict.fromkeys(scopes))
    unsupported_scopes = sorted(set(requested_scopes) - set(GOOGLE_SCOPES))
    if not requested_scopes or unsupported_scopes:
        raise ValueError(
            "Requested OAuth scopes must be a non-empty subset of the configured Google scopes"
        )
    if flow_factory is None:
        from google_auth_oauthlib.flow import InstalledAppFlow

        flow_factory = InstalledAppFlow

    flow = flow_factory.from_client_secrets_file(
        str(client_path),
        scopes=requested_scopes,
    )
    credentials = flow.run_local_server(
        port=0,
        open_browser=True,
        access_type="offline",
        prompt="consent",
    )
    granted_scopes = set(
        getattr(credentials, "granted_scopes", None)
        or getattr(credentials, "scopes", None)
        or ()
    )
    missing_scopes = sorted(set(requested_scopes) - granted_scopes)
    if missing_scopes:
        raise RuntimeError(
            "Google did not grant all required scopes: " + ", ".join(missing_scopes)
        )
    if not getattr(credentials, "refresh_token", None):
        raise RuntimeError(
            "Google did not return a refresh token. Re-run authorization and approve offline access."
        )

    token_info = json.loads(credentials.to_json())
    if not isinstance(token_info, dict):
        raise ValueError("Google OAuth flow returned an invalid token document")
    token_info["scopes"] = requested_scopes
    target_path = Path(token_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target_path.parent,
            prefix=f".{target_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(json.dumps(token_info, indent=2) + "\n")
        os.chmod(temporary_path, 0o600)
        os.replace(temporary_path, target_path)
        temporary_path = None
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()
    return target_path
