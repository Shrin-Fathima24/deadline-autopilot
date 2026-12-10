"""Authorize Gmail readonly, Calendar events, and Sheets access for this user."""

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import get_settings
from tools.google_auth import GOOGLE_SCOPES, authenticate_google


def main(argv: list[str] | None = None) -> int:
    """Run the local browser-based Google OAuth consent flow."""
    settings = get_settings()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--client-secrets",
        type=Path,
        default=Path(settings.google_oauth_client_secrets_path),
        help="Desktop OAuth client JSON downloaded from Google Cloud Console",
    )
    parser.add_argument(
        "--token-path",
        type=Path,
        default=Path(settings.google_oauth_token_path),
        help="Path for the local authorized-user token",
    )
    args = parser.parse_args(argv)
    token_path = authenticate_google(args.client_secrets, args.token_path)
    print(f"Google OAuth token saved to {token_path}")
    print("Authorized scopes:")
    for scope in GOOGLE_SCOPES:
        print(f"- {scope}")
    print("Keep this token private; it is excluded from Git by the secrets/ ignore rule.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
