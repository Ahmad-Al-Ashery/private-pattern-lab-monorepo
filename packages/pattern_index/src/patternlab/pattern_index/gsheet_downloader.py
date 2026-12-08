"""Download a Google Sheet as an .xlsx file.

Usage from another file:

    from gsheet_downloader import download_sheet_as_xlsx

    path = download_sheet_as_xlsx(
        spreadsheet="https://docs.google.com/spreadsheets/d/<ID>/edit",  # or just the ID
        credentials="service_account.json",  # path, dict, or google.auth Credentials
        output_path="report.xlsx",
    )
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from typing import Any

from google.auth.credentials import Credentials
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import credentials as user_credentials
from google.oauth2 import service_account

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]

_EXPORT_URL = "https://docs.google.com/spreadsheets/d/{id}/export?format=xlsx"
_ID_RE = re.compile(r"/spreadsheets/d/([a-zA-Z0-9-_]+)")

CredentialsInput = str | os.PathLike | Mapping[str, Any] | Credentials


def _extract_spreadsheet_id(spreadsheet: str) -> str:
    """Accept either a full Google Sheets URL or a bare spreadsheet ID."""
    match = _ID_RE.search(spreadsheet)
    return match.group(1) if match else spreadsheet.strip()


def _build_credentials(creds: CredentialsInput) -> Credentials:
    """Turn a path / dict / Credentials object into google-auth Credentials.

    Supported inputs:
      - google.auth Credentials object (used as-is)
      - path to a JSON key file (service account or authorized_user)
      - dict with the same JSON content
    """
    if isinstance(creds, Credentials):
        return creds

    if isinstance(creds, (str, os.PathLike)):
        with open(creds, "r", encoding="utf-8") as f:
            info = json.load(f)
    elif isinstance(creds, Mapping):
        info = dict(creds)
    else:
        raise TypeError(
            "credentials must be a file path, a dict, or a google.auth Credentials object"
        )

    cred_type = info.get("type")
    if cred_type == "service_account":
        return service_account.Credentials.from_service_account_info(
            info, scopes=SCOPES
        )
    if cred_type == "authorized_user":
        return user_credentials.Credentials.from_authorized_user_info(
            info, scopes=SCOPES
        )
    raise ValueError(
        f"Unsupported credentials type {cred_type!r}; expected 'service_account' or 'authorized_user'"
    )


def download_sheet_as_xlsx(
    spreadsheet: str,
    credentials: CredentialsInput,
    output_path: str | os.PathLike,
    timeout: float = 120,
) -> str:
    """Download a Google Sheet (all tabs) as an .xlsx file.

    Args:
        spreadsheet: Spreadsheet ID or full Google Sheets URL.
        credentials: Path to a JSON key file, the parsed JSON as a dict,
            or a google.auth Credentials object. If using a service account,
            the sheet must be shared with the service account's email.
        output_path: Where to save the .xlsx file.
        timeout: Request timeout in seconds.

    Returns:
        The absolute path of the saved file.

    Raises:
        PermissionError: If the credentials can't access the sheet (401/403).
        FileNotFoundError: If the sheet doesn't exist (404).
        requests.HTTPError: For other HTTP errors.
    """
    sheet_id = _extract_spreadsheet_id(spreadsheet)
    session = AuthorizedSession(_build_credentials(credentials))

    with session.get(
        _EXPORT_URL.format(id=sheet_id), stream=True, timeout=timeout
    ) as resp:
        if resp.status_code in (401, 403):
            raise PermissionError(
                f"Access denied to spreadsheet {sheet_id} (HTTP {resp.status_code}). "
                "Make sure it is shared with the account behind these credentials."
            )
        if resp.status_code == 404:
            raise FileNotFoundError(f"Spreadsheet {sheet_id} not found.")
        resp.raise_for_status()

        content_type = resp.headers.get("Content-Type", "")
        if "spreadsheetml" not in content_type and "octet-stream" not in content_type:
            # Google returns an HTML login/error page instead of the file when auth fails silently.
            raise PermissionError(
                f"Unexpected response type {content_type!r}; the sheet is probably not accessible."
            )

        output_path = os.path.abspath(output_path)
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        with open(output_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1024 * 64):
                if chunk:
                    f.write(chunk)

    return output_path
