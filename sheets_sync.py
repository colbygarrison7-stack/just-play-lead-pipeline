"""Google Sheets sync & deduplication module for Just Play Lead Pipeline.

Supports two authentication backends automatically:
1. Connected `gsheets` CLI plugin (zero Google Cloud key setup required).
2. Direct `gspread` API via Service Account JSON key (`credentials/service_account.json`)
   or OAuth client JSON (`credentials/oauth_client.json`).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Iterable, Optional

import gspread
from google.oauth2.service_account import Credentials as ServiceAccountCredentials
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

import config
from scraper import LeadRecord

logger = logging.getLogger("just_play_pipeline.sheets_sync")

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.file",
]

GSHEETS_CLI_CANDIDATES = [
    "/opt/antigravity/bin/gsheets",
    "/opt/antigravity/plugins/gsheets/skills/gsheets/scripts/gsheets",
]


class MissingCredentialsError(FileNotFoundError):
    """Raised when neither a connected gsheets CLI nor Google API credentials are available."""


def _find_gsheets_cli() -> Optional[str]:
    found = shutil.which("gsheets")
    if found:
        return found
    for path in GSHEETS_CLI_CANDIDATES:
        if Path(path).exists():
            return path
    return None


def _col_letter(zero_based_idx: int) -> str:
    """Convert 0-based column index to A1 column letters (0 -> A, 25 -> Z, 26 -> AA)."""
    idx = zero_based_idx + 1
    letters: list[str] = []
    while idx > 0:
        idx, rem = divmod(idx - 1, 26)
        letters.append(chr(ord("A") + rem))
    return "".join(reversed(letters))


def _quote_sheet_name(title: str) -> str:
    escaped = title.replace("'", "''")
    return f"'{escaped}'" if any(ch in title for ch in (" ", "-", ".", "!")) else escaped


class GSheetsCLISync:
    """Sync backend powered by the connected `gsheets` CLI plugin."""

    def __init__(
        self,
        sheet_id: str = config.GOOGLE_SHEET_ID,
        worksheet_name: str = config.GOOGLE_WORKSHEET_NAME,
        cli_path: Optional[str] = None,
    ):
        self.sheet_id = sheet_id
        self.worksheet_name = worksheet_name
        self.cli_path = cli_path or _find_gsheets_cli()
        self._sheet_title: Optional[str] = None
        self._headers: list[str] = []

    def is_authenticated(self) -> bool:
        if not self.cli_path:
            return False
        try:
            res = subprocess.run(
                [self.cli_path, "auth", "status"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            out = (res.stdout + "\n" + res.stderr).lower()
            return res.returncode == 0 and "logged in" in out and "not logged in" not in out
        except Exception:
            return False

    def _run_cli(self, args: list[str], timeout: int = 30) -> str:
        if not self.cli_path:
            raise MissingCredentialsError("gsheets CLI not found.")
        cmd = [self.cli_path, *args]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if res.returncode != 0:
            err = (res.stderr or res.stdout).strip()
            raise RuntimeError(f"gsheets command failed ({' '.join(args)}): {err}")
        return res.stdout

    def connect(self) -> str:
        if self._sheet_title is not None:
            return self._sheet_title

        raw_sheets = self._run_cli(["readonly", "list-sheets", self.sheet_id, "--json"])
        parsed = json.loads(raw_sheets)
        sheets_list = parsed if isinstance(parsed, list) else parsed.get("sheets", parsed.get("data", []))
        titles: list[str] = []
        for item in sheets_list:
            if isinstance(item, str):
                titles.append(item)
            elif isinstance(item, dict):
                t = item.get("title") or item.get("name") or item.get("properties", {}).get("title")
                if t:
                    titles.append(t)

        if self.worksheet_name:
            if titles and self.worksheet_name not in titles:
                raise ValueError(f"Worksheet '{self.worksheet_name}' not found in {titles}")
            title = self.worksheet_name
        else:
            title = titles[0] if titles else "Sheet1"

        self._sheet_title = title
        header_range = f"{_quote_sheet_name(title)}!1:1"
        raw_hdr = self._run_cli(["readonly", "read", self.sheet_id, header_range, "--json"])
        hdr_rows = _extract_rows_from_json(raw_hdr)
        existing_headers = [str(h).strip() for h in (hdr_rows[0] if hdr_rows else [])]

        if not any(existing_headers):
            logger.info("Worksheet '%s' is empty; initializing header row via gsheets CLI.", title)
            self._batch_ops([{"op": "write", "range": f"{_quote_sheet_name(title)}!A1", "data": [config.SHEET_HEADERS]}])
            existing_headers = list(config.SHEET_HEADERS)
        else:
            missing = [
                h for h in config.SHEET_HEADERS if h.lower() not in {eh.lower() for eh in existing_headers}
            ]
            if missing:
                logger.warning("Worksheet '%s' missing expected headers: %s", title, missing)

        self._headers = existing_headers
        logger.info("Connected to Google Sheet %s (tab: '%s') via gsheets CLI.", self.sheet_id, title)
        return title

    def _batch_ops(self, ops: list[dict]) -> str:
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tmp:
            json.dump(ops, tmp)
            tmp_path = Path(tmp.name)
        try:
            return self._run_cli(["mutate", "batch", self.sheet_id, "-f", str(tmp_path)], timeout=45)
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass

    def _find_header_index(self, target_header: str) -> Optional[int]:
        target_low = target_header.strip().lower()
        for idx, h in enumerate(self._headers):
            if h.strip().lower() == target_low:
                return idx
        return None

    def get_existing_emails(self) -> set[str]:
        title = self.connect()
        email_col_idx = self._find_header_index("Direct Email")
        if email_col_idx is None:
            email_col_idx = config.SHEET_HEADERS.index("Direct Email")
        col = _col_letter(email_col_idx)
        col_range = f"{_quote_sheet_name(title)}!{col}2:{col}50000"
        raw = self._run_cli(["readonly", "read", self.sheet_id, col_range, "--json"])
        rows = _extract_rows_from_json(raw)
        emails: set[str] = set()
        for row in rows:
            if row:
                cleaned = str(row[0]).strip().lower()
                if cleaned and "@" in cleaned:
                    emails.add(cleaned)
        logger.info("Loaded %d existing emails from Google Sheet via gsheets CLI.", len(emails))
        return emails

    def _map_lead_to_sheet_columns(self, lead: LeadRecord) -> list[str]:
        lead_map = {k.lower(): v for k, v in lead.to_dict().items()}
        if not self._headers:
            return lead.to_sheet_row()
        return [lead_map.get(header.strip().lower(), "") for header in self._headers]

    def append_leads(self, leads: Iterable[LeadRecord], chunk_size: int = 25) -> dict[str, int]:
        title = self.connect()
        existing_emails = self.get_existing_emails()

        rows_to_append: list[list[str]] = []
        submitted = 0
        skipped_duplicates = 0

        for lead in leads:
            submitted += 1
            email_norm = lead.direct_email.strip().lower()
            if not email_norm or email_norm in existing_emails:
                skipped_duplicates += 1
                logger.info("Deduplicated (already in sheet or batch): %s", email_norm)
                continue
            existing_emails.add(email_norm)
            lead.outreach_status = config.DEFAULT_OUTREACH_STATUS
            rows_to_append.append(self._map_lead_to_sheet_columns(lead))

        appended = 0
        target_range = f"{_quote_sheet_name(title)}!A1"
        for i in range(0, len(rows_to_append), chunk_size):
            batch = rows_to_append[i : i + chunk_size]
            self._batch_ops([{"op": "append", "range": target_range, "data": batch}])
            appended += len(batch)
            logger.info("Appended %d/%d new rows to '%s' via gsheets CLI.", appended, len(rows_to_append), title)

        return {
            "submitted": submitted,
            "skipped_duplicates": skipped_duplicates,
            "appended": appended,
        }

    def verify_connection(self) -> dict:
        title = self.connect()
        existing_emails = self.get_existing_emails()
        missing_headers = [
            h for h in config.SHEET_HEADERS if h.lower() not in {eh.lower() for eh in self._headers}
        ]
        return {
            "backend": "gsheets-cli",
            "spreadsheet_id": self.sheet_id,
            "worksheet_title": title,
            "headers_found": self._headers,
            "missing_headers": missing_headers,
            "existing_email_count": len(existing_emails),
        }


def _extract_rows_from_json(raw_json: str) -> list[list]:
    """Normalize gsheets --json output shapes into a list of rows."""
    text = raw_json.strip()
    if not text:
        return []
    parsed = json.loads(text)
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict):
        for key in ("values", "rows", "data"):
            if isinstance(parsed.get(key), list):
                return parsed[key]
    return []


class SheetsSync:
    """Unified Google Sheets sync (auto-selects gsheets CLI plugin or gspread API)."""

    def __init__(
        self,
        sheet_id: str = config.GOOGLE_SHEET_ID,
        worksheet_name: str = config.GOOGLE_WORKSHEET_NAME,
        service_account_file: Path = config.GOOGLE_SERVICE_ACCOUNT_FILE,
        oauth_client_file: Path = config.GOOGLE_OAUTH_CLIENT_FILE,
        oauth_token_file: Path = config.GOOGLE_OAUTH_TOKEN_FILE,
    ):
        self.sheet_id = sheet_id
        self.worksheet_name = worksheet_name
        self.service_account_file = Path(service_account_file)
        self.oauth_client_file = Path(oauth_client_file)
        self.oauth_token_file = Path(oauth_token_file)
        self._client: Optional[gspread.Client] = None
        self._worksheet: Optional[gspread.Worksheet] = None
        self._headers: list[str] = []
        self._cli_backend: Optional[GSheetsCLISync] = None

    def _use_cli_backend(self) -> Optional[GSheetsCLISync]:
        if self._worksheet is not None:
            return None
        if self._cli_backend is not None:
            return self._cli_backend
        # Prefer explicit service account JSON (env var or file) if configured
        if os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip():
            return None
        if self.service_account_file.exists() or self.oauth_client_file.exists():
            return None
        candidate = GSheetsCLISync(sheet_id=self.sheet_id, worksheet_name=self.worksheet_name)
        if candidate.is_authenticated():
            self._cli_backend = candidate
            return self._cli_backend
        return None

    def _authenticate(self) -> gspread.Client:
        sa_json_env = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
        if sa_json_env:
            logger.info("Authenticating with Google Service Account from GOOGLE_SERVICE_ACCOUNT_JSON env var.")
            info = json.loads(sa_json_env)
            creds = ServiceAccountCredentials.from_service_account_info(info, scopes=SCOPES)
            return gspread.authorize(creds)

        if self.service_account_file.exists():
            logger.info("Authenticating with Google Service Account: %s", self.service_account_file)
            creds = ServiceAccountCredentials.from_service_account_file(
                str(self.service_account_file), scopes=SCOPES
            )
            return gspread.authorize(creds)

        if self.oauth_client_file.exists():
            logger.info("Authenticating with Google OAuth client: %s", self.oauth_client_file)
            return gspread.oauth(
                credentials_filename=str(self.oauth_client_file),
                authorized_user_filename=str(self.oauth_token_file),
            )

        raise MissingCredentialsError(
            f"No active Google Sheets authentication found.\n"
            f"Set GOOGLE_SERVICE_ACCOUNT_JSON, connect the gsheets plugin, OR place a Service Account JSON key at:\n"
            f"  {self.service_account_file}\n"
            f"See README.md for step-by-step setup instructions."
        )

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        retry=retry_if_exception_type(gspread.exceptions.APIError),
        reraise=True,
    )
    def connect(self) -> gspread.Worksheet:
        """Open the target spreadsheet and worksheet via gspread, ensuring exact headers exist."""
        if self._worksheet is not None:
            return self._worksheet

        self._client = self._authenticate()
        spreadsheet = self._client.open_by_key(self.sheet_id)
        logger.info("Connected to Google Sheet: '%s' (%s)", spreadsheet.title, self.sheet_id)

        if self.worksheet_name:
            ws = spreadsheet.worksheet(self.worksheet_name)
        else:
            ws = spreadsheet.sheet1

        existing_headers = [h.strip() for h in ws.row_values(1)]
        if not any(existing_headers):
            logger.info("Worksheet '%s' is empty; initializing header row.", ws.title)
            ws.append_row(config.SHEET_HEADERS, value_input_option="USER_ENTERED")
            existing_headers = list(config.SHEET_HEADERS)
        else:
            missing = [
                h for h in config.SHEET_HEADERS if h.lower() not in {eh.lower() for eh in existing_headers}
            ]
            if missing:
                logger.warning(
                    "Worksheet '%s' is missing expected headers: %s. Found: %s",
                    ws.title,
                    missing,
                    existing_headers,
                )

        self._worksheet = ws
        self._headers = existing_headers
        return ws

    def _find_header_index(self, target_header: str) -> Optional[int]:
        target_low = target_header.strip().lower()
        for idx, h in enumerate(self._headers):
            if h.strip().lower() == target_low:
                return idx
        return None

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        retry=retry_if_exception_type(gspread.exceptions.APIError),
        reraise=True,
    )
    def get_existing_emails(self) -> set[str]:
        """Pull all existing emails from the 'Direct Email' column for strict deduplication."""
        cli = self._use_cli_backend()
        if cli is not None:
            return cli.get_existing_emails()

        ws = self.connect()
        email_col_idx = self._find_header_index("Direct Email")
        if email_col_idx is None:
            email_col_idx = config.SHEET_HEADERS.index("Direct Email")

        raw_values = ws.col_values(email_col_idx + 1)
        emails: set[str] = set()
        for val in raw_values[1:]:
            cleaned = val.strip().lower()
            if cleaned and "@" in cleaned:
                emails.add(cleaned)

        logger.info("Loaded %d existing emails from Google Sheet for deduplication.", len(emails))
        return emails

    def _map_lead_to_sheet_columns(self, lead: LeadRecord) -> list[str]:
        lead_map = {k.lower(): v for k, v in lead.to_dict().items()}
        if not self._headers:
            return lead.to_sheet_row()
        return [lead_map.get(header.strip().lower(), "") for header in self._headers]

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=12),
        retry=retry_if_exception_type(gspread.exceptions.APIError),
        reraise=True,
    )
    def append_leads(self, leads: Iterable[LeadRecord], chunk_size: int = 25) -> dict[str, int]:
        """Deduplicate leads against live Google Sheet emails and append net-new rows."""
        cli = self._use_cli_backend()
        if cli is not None:
            return cli.append_leads(leads, chunk_size=chunk_size)

        ws = self.connect()
        existing_emails = self.get_existing_emails()

        rows_to_append: list[list[str]] = []
        submitted = 0
        skipped_duplicates = 0

        for lead in leads:
            submitted += 1
            email_norm = lead.direct_email.strip().lower()
            if not email_norm or email_norm in existing_emails:
                skipped_duplicates += 1
                logger.info("Deduplicated (already in sheet or batch): %s", email_norm)
                continue
            existing_emails.add(email_norm)
            lead.outreach_status = config.DEFAULT_OUTREACH_STATUS
            rows_to_append.append(self._map_lead_to_sheet_columns(lead))

        appended = 0
        for i in range(0, len(rows_to_append), chunk_size):
            batch = rows_to_append[i : i + chunk_size]
            ws.append_rows(batch, value_input_option="USER_ENTERED", table_range="A1")
            appended += len(batch)
            logger.info("Appended %d/%d new rows to '%s'.", appended, len(rows_to_append), ws.title)

        return {
            "submitted": submitted,
            "skipped_duplicates": skipped_duplicates,
            "appended": appended,
        }

    def verify_connection(self) -> dict:
        cli = self._use_cli_backend()
        if cli is not None:
            return cli.verify_connection()

        ws = self.connect()
        existing_emails = self.get_existing_emails()
        missing_headers = [
            h for h in config.SHEET_HEADERS if h.lower() not in {eh.lower() for eh in self._headers}
        ]
        return {
            "backend": "gspread",
            "spreadsheet_id": self.sheet_id,
            "worksheet_title": ws.title,
            "headers_found": self._headers,
            "missing_headers": missing_headers,
            "existing_email_count": len(existing_emails),
        }


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    )
    parser = argparse.ArgumentParser(description="Verify or sync Just Play Lead Pipeline Google Sheet.")
    parser.add_argument("--verify", action="store_true", help="Verify Google Sheets credentials and headers.")
    args = parser.parse_args()

    sync = SheetsSync()
    if args.verify:
        try:
            info = sync.verify_connection()
        except Exception as exc:
            print(f"[ERROR] Google Sheets verification failed:\n{exc}", file=sys.stderr)
            return 1
        print(f"[OK] Successfully connected to Google Sheet ({info.get('backend', 'gspread')})!")
        print(f"  Spreadsheet ID : {info['spreadsheet_id']}")
        print(f"  Worksheet      : {info['worksheet_title']}")
        print(f"  Headers        : {info['headers_found']}")
        print(f"  Missing Headers: {info['missing_headers'] or 'None'}")
        print(f"  Existing Emails: {info['existing_email_count']}")
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
