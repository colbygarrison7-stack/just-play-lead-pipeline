#!/usr/bin/env python3
"""Automated personalized cold-outreach email sender for Just Play Lead Pipeline.

Reads rows marked "Ready to Send" from Google Sheets, builds a personalized email
matching Colby's template, sends via Gmail SMTP with human-like pacing, and
immediately updates each row's Outreach Status to "Sent" to prevent double-sending.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import random
import re
import smtplib
import ssl
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

import gspread
from google.oauth2.service_account import Credentials as ServiceAccountCredentials

import config
from filters import NON_NAME_WORDS, is_valid_person_name, is_valid_raw_email, normalize_whitespace
from sheets_sync import GSheetsCLISync, SCOPES, _col_letter, _extract_rows_from_json, _find_gsheets_cli, _quote_sheet_name

logger = logging.getLogger("just_play_pipeline.outreach")

# Extra words that should never appear as "Coach <Word>" in a greeting
BAD_SURNAME_WORDS = NON_NAME_WORDS | {
    "cheer", "present", "ab", "also", "inc", "llc", "club", "team",
    "basketball", "volleyball", "sports", "academy", "athletics",
}

AGE_SPAN_RE = re.compile(r"\b(\d{1,2}U\s*[–-]\s*\d{1,2}U|\d{1,2}(?:st|nd|rd|th)\s*[–-]\s*\d{1,2}(?:st|nd|rd|th)\s+grade)\b", re.I)
SINGLE_AGE_RE = re.compile(r"\b(\d{1,2}U)\b")
CIRCUIT_RE = re.compile(r"^Competes in\s+(.+)$", re.I)


@dataclass
class SheetLeadRow:
    row_number: int  # 1-indexed sheet row
    date_added: str
    club_name: str
    sport: str
    city_state: str
    coach_first_name: str
    coach_last_name: str
    title_role: str
    direct_email: str
    size_note: str
    personalization_hook: str
    outreach_status: str


@dataclass
class RenderedEmail:
    to_email: str
    subject: str
    body: str
    greeting_name: str
    row_number: int
    club_name: str


def clean_club_name_for_email(club_name: str) -> str:
    """Make club name read naturally in an email subject and opener."""
    name = normalize_whitespace(club_name)
    # Strip tagline after pipe or dash (e.g., "Run The Show | Basketball Betterment" -> "Run The Show")
    if " | " in name:
        left = name.split(" | ", 1)[0].strip()
        if len(left) >= 4:
            name = left
    # Strip trailing corporate suffixes
    name = re.sub(r",?\s*\b(?:Inc\.?|LLC|L\.L\.C\.|Corp\.?)\b\.?$", "", name, flags=re.I).strip()
    # Fix camel-cased squished club names like "Unifiedvolleyball"
    name = re.sub(r"([a-z])(volleyball|basketball)\b", r"\1 \2", name, flags=re.I)
    if name.lower().endswith(" volleyball") or name.lower().endswith(" basketball"):
        parts = name.split()
        parts[-1] = parts[-1].title()
        name = " ".join(parts)
    return name


def resolve_coach_last_name(lead: SheetLeadRow) -> Optional[str]:
    """
    Validate and resolve the coach's surname for 'Hey Coach [Last Name],'.
    Handles reversed First/Last when email is first.last@, and returns None
    if the scraped name looks invalid so we fall back safely to 'Hey Coach,'.
    """
    first = lead.coach_first_name.strip(" .,-")
    last = lead.coach_last_name.strip(" .,-")
    email_local = lead.direct_email.strip().lower().split("@", 1)[0]

    # Auto-detect reversed First/Last (e.g. First="Williams", Last="Kyle", email="kyle.williams@...")
    m_fl = re.match(r"^([a-z]{2,18})[._-]([a-z]{2,18})\d*$", email_local)
    if m_fl and first and last:
        e_first, e_last = m_fl.group(1), m_fl.group(2)
        if last.lower() == e_first and first.lower() == e_last:
            first, last = last, first

    if not last or len(last) < 3:
        return None
    if last.lower().endswith("'s"):
        return None
    if last.lower() in BAD_SURNAME_WORDS:
        return None
    if not re.match(r"^[A-Z][a-zA-Z'-]{2,20}$", last):
        return None

    # Reject if last name is part of the club name (e.g. "Kenosha Baller's" or "Cyclones Also")
    club_tokens = set(re.findall(r"[a-z]+", lead.club_name.lower()))
    if first.lower() in club_tokens and last.lower() in club_tokens:
        return None
    if first.lower() in BAD_SURNAME_WORDS and last.lower() not in email_local:
        return None

    # If first name is valid too, double-check with standard person validator
    if first and not is_valid_person_name(first, last):
        # Allow if the surname explicitly matches the email local part
        if last.lower() not in email_local:
            return None

    return last


def _clean_city_for_email(city_state: str) -> str:
    cs = normalize_whitespace(city_state)
    if not cs or cs.lower().startswith("city,"):
        # e.g., bad "City, VA" -> just "Virginia" or omit
        parts = [p.strip() for p in cs.split(",")]
        return parts[-1] if len(parts) == 2 and len(parts[-1]) == 2 else ""
    return cs


def build_personalized_opener(lead: SheetLeadRow, clean_club: str) -> str:
    """Generate one natural, human-sounding personalized sentence tailored to the club."""
    sport_low = (lead.sport or "youth sports").strip().lower()
    city = _clean_city_for_email(lead.city_state)
    hook = normalize_whitespace(lead.personalization_hook)
    hook_low = hook.lower()
    size_note = normalize_whitespace(lead.size_note)

    # 1. Manual payment / PDF registration hook (highest relevance to Just Play!)
    if any(k in hook_low for k in ("venmo", "zelle", "check payable", "mail a check", "pdf registration", "paper form", "register at the door")):
        if "venmo" in hook_low or "zelle" in hook_low:
            return (
                f"I came across {clean_club} and noticed you're collecting some registration payments "
                f"through Venmo/manual options—figuring that creates extra admin work outside the gym."
            )
        return (
            f"I came across {clean_club} and noticed you're still handling registration forms manually—"
            f"figuring that takes up a lot of extra time outside the gym."
        )

    # 2. Specific tournament / circuit (filter out accidental wrong-sport matches like "Field Hockey")
    m_circ = CIRCUIT_RE.match(hook)
    if m_circ:
        circuit = m_circ.group(1).strip(" .\"'")
        bad_sports = ("hockey", "soccer", "lacrosse", "baseball", "softball", "football", "swim")
        if 6 <= len(circuit) <= 55 and not any(bs in circuit.lower() for bs in bad_sports):
            return f"I came across {clean_club} and saw your {sport_low} teams competing in the {circuit}."

    # 3. Age / grade divisions span (e.g., 15U–17U or 4th–7th grade)
    div_source = f"{size_note} {hook}"
    m_span = AGE_SPAN_RE.search(div_source)
    if m_span:
        span = m_span.group(1).replace("3th", "3rd")
        loc_suffix = f" in {city}" if city else ""
        return f"I came across {clean_club} and saw you're running competitive {sport_low} teams across {span}{loc_suffix}."

    m_single = SINGLE_AGE_RE.search(div_source)
    if m_single:
        loc_suffix = f" in {city}" if city else ""
        return f"I came across {clean_club} and saw your {m_single.group(1)} {sport_low} program{loc_suffix}."

    # 4. Clean club + city fallback
    if city:
        return f"I came across {clean_club} and saw the work you're doing with youth {sport_low} in {city}."
    return f"I came across {clean_club} and saw the work you're doing with your youth {sport_low} program."


def build_personalized_email(
    lead: SheetLeadRow,
    sender_name: str = "Colby",
    sender_phone: str = "8088077097",
    sender_company: str = "JUST PLAY",
) -> RenderedEmail:
    """Render subject and plain-text body using Colby's exact template + clean personalization."""
    clean_club = clean_club_name_for_email(lead.club_name)
    last_name = resolve_coach_last_name(lead)
    greeting = f"Hey Coach {last_name}," if last_name else "Hey Coach,"
    opener = build_personalized_opener(lead, clean_club)

    subject = f"Quick question about {clean_club}"
    body = (
        f"{greeting}\n\n"
        f"{opener}\n\n"
        f"Most youth sports organizations are run by coaches who spend just as much time managing "
        f"the business as they do actually coaching.\n\n"
        f"At Just Play, we take care of the administrative side of running your organization so you "
        f"can focus on your players. We handle player registration, collecting payments, scheduling, "
        f"parent communication, and other day-to-day operations. Think of us as your back-office team, "
        f"without having to hire additional staff.\n\n"
        f"Whether you're running a few teams or an entire club, our goal is to take the busywork off "
        f"your plate and make running your organization easier.\n\n"
        f"If this sounds useful, I'd love to get on a quick call, learn how you're currently managing "
        f"things, and see where we could help.\n\n"
        f"Thanks,\n"
        f"{sender_name}\n"
        f"{sender_phone}\n"
        f"{sender_company}\n"
    )
    return RenderedEmail(
        to_email=lead.direct_email.strip(),
        subject=subject,
        body=body,
        greeting_name=last_name or "(generic Coach)",
        row_number=lead.row_number,
        club_name=clean_club,
    )


class OutreachSheetClient:
    """Reads Ready-to-Send rows and updates Outreach Status -> 'Sent' per row."""

    def __init__(
        self,
        sheet_id: str = config.GOOGLE_SHEET_ID,
        worksheet_name: str = config.GOOGLE_WORKSHEET_NAME,
    ):
        self.sheet_id = sheet_id
        self.worksheet_name = worksheet_name or "Just Play Lead Pipeline"
        self._gspread_ws: Optional[gspread.Worksheet] = None
        self._cli: Optional[GSheetsCLISync] = None
        self._headers: list[str] = []

    def _connect(self) -> None:
        if self._gspread_ws is not None or self._cli is not None:
            return

        sa_json_env = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
        if sa_json_env:
            creds = ServiceAccountCredentials.from_service_account_info(json.loads(sa_json_env), scopes=SCOPES)
            gc = gspread.authorize(creds)
            ss = gc.open_by_key(self.sheet_id)
            self._gspread_ws = ss.worksheet(self.worksheet_name) if self.worksheet_name else ss.sheet1
            self._headers = [h.strip() for h in self._gspread_ws.row_values(1)]
            return

        if config.GOOGLE_SERVICE_ACCOUNT_FILE.exists():
            creds = ServiceAccountCredentials.from_service_account_file(
                str(config.GOOGLE_SERVICE_ACCOUNT_FILE), scopes=SCOPES
            )
            gc = gspread.authorize(creds)
            ss = gc.open_by_key(self.sheet_id)
            self._gspread_ws = ss.worksheet(self.worksheet_name) if self.worksheet_name else ss.sheet1
            self._headers = [h.strip() for h in self._gspread_ws.row_values(1)]
            return

        cli = GSheetsCLISync(sheet_id=self.sheet_id, worksheet_name=self.worksheet_name)
        if cli.is_authenticated():
            cli.connect()
            self._cli = cli
            self._headers = list(cli._headers)
            return

        raise RuntimeError(
            "No Google Sheets auth found. Set GOOGLE_SERVICE_ACCOUNT_JSON, place "
            "credentials/service_account.json, or connect the gsheets plugin."
        )

    def _col_idx(self, name: str, fallback: int) -> int:
        low = name.lower()
        for i, h in enumerate(self._headers):
            if h.strip().lower() == low:
                return i
        return fallback

    def fetch_ready_leads(self) -> list[SheetLeadRow]:
        """Return all rows with Outreach Status == 'Ready to Send', excluding already-contacted emails."""
        self._connect()
        if self._gspread_ws is not None:
            all_rows = self._gspread_ws.get_all_values()
        else:
            assert self._cli is not None
            tab = _quote_sheet_name(self._cli._sheet_title or self.worksheet_name)
            raw = self._cli._run_cli(["readonly", "read", self.sheet_id, f"{tab}!A1:K50000", "--json"])
            all_rows = _extract_rows_from_json(raw)

        if len(all_rows) <= 1:
            return []

        idx_date = self._col_idx("Date Added", 0)
        idx_club = self._col_idx("Club Name", 1)
        idx_sport = self._col_idx("Sport", 2)
        idx_city = self._col_idx("City/State", 3)
        idx_first = self._col_idx("Coach First Name", 4)
        idx_last = self._col_idx("Coach Last Name", 5)
        idx_title = self._col_idx("Title/Role", 6)
        idx_email = self._col_idx("Direct Email", 7)
        idx_size = self._col_idx("Team Count / Size Note", 8)
        idx_hook = self._col_idx("Personalization Hook", 9)
        idx_status = self._col_idx("Outreach Status", 10)

        def _cell(row: list, idx: int) -> str:
            return str(row[idx]).strip() if idx < len(row) else ""

        # Track every email already Sent / Replied / Booked / Do Not Contact so we NEVER double-send
        already_contacted: set[str] = set()
        for row in all_rows[1:]:
            em = _cell(row, idx_email).lower()
            st = _cell(row, idx_status).lower()
            if em and st and st != "ready to send":
                already_contacted.add(em)

        ready: list[SheetLeadRow] = []
        seen_in_queue: set[str] = set()

        for row_num, row in enumerate(all_rows[1:], start=2):
            status = _cell(row, idx_status)
            if status.lower() != "ready to send":
                continue
            email = _cell(row, idx_email)
            em_low = email.lower()
            if not email or not is_valid_raw_email(em_low):
                logger.warning("Skipping row %d: invalid email '%s'", row_num, email)
                continue
            if em_low in already_contacted or em_low in seen_in_queue:
                logger.info("Skipping row %d (%s): already contacted or duplicate in queue", row_num, email)
                continue
            seen_in_queue.add(em_low)
            ready.append(
                SheetLeadRow(
                    row_number=row_num,
                    date_added=_cell(row, idx_date),
                    club_name=_cell(row, idx_club),
                    sport=_cell(row, idx_sport),
                    city_state=_cell(row, idx_city),
                    coach_first_name=_cell(row, idx_first),
                    coach_last_name=_cell(row, idx_last),
                    title_role=_cell(row, idx_title),
                    direct_email=email,
                    size_note=_cell(row, idx_size),
                    personalization_hook=_cell(row, idx_hook),
                    outreach_status=status,
                )
            )

        logger.info("Found %d eligible 'Ready to Send' leads in Google Sheet.", len(ready))
        return ready

    def mark_row_status(self, row_number: int, status: str = "Sent") -> None:
        """Immediately mark a single row's Outreach Status column in Google Sheets."""
        self._connect()
        status_col_idx = self._col_idx("Outreach Status", 10)
        if self._gspread_ws is not None:
            self._gspread_ws.update_cell(row_number, status_col_idx + 1, status)
        else:
            assert self._cli is not None
            tab = _quote_sheet_name(self._cli._sheet_title or self.worksheet_name)
            col_let = _col_letter(status_col_idx)
            self._cli._batch_ops(
                [{"op": "write", "range": f"{tab}!{col_let}{row_number}", "data": [[status]]}]
            )


def send_via_gmail_smtp(
    gmail_address: str,
    gmail_app_password: str,
    rendered: RenderedEmail,
    sender_display_name: str = "Colby | Just Play",
    reply_to: Optional[str] = None,
    override_to: Optional[str] = None,
) -> None:
    """Send one plain-text email over Gmail SSL SMTP (smtp.gmail.com:465)."""
    msg = EmailMessage()
    msg["From"] = f"{sender_display_name} <{gmail_address}>"
    msg["To"] = override_to or rendered.to_email
    msg["Reply-To"] = (reply_to or gmail_address).strip()
    msg["Subject"] = f"[TEST PREVIEW] {rendered.subject}" if override_to else rendered.subject
    msg.set_content(rendered.body)

    context = ssl.create_default_context()
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=context, timeout=25) as server:
        server.login(gmail_address, gmail_app_password)
        server.send_message(msg)


def _configure_logging(verbose: bool = False) -> None:
    log_file = config.LOGS_DIR / "outreach.log"
    root = logging.getLogger("just_play_pipeline")
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.handlers.clear()
    fmt = logging.Formatter("%(asctime)s | %(levelname)-7s | %(name)s | %(message)s")

    fh = RotatingFileHandler(log_file, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    root.addHandler(fh)
    root.addHandler(ch)


def _append_outreach_audit_csv(rows: list[dict[str, str]]) -> Optional[Path]:
    if not rows:
        return None
    out_path = config.OUTPUT_DIR / f"outreach_{datetime.now().strftime('%Y-%m-%d_%H%M%S')}.csv"
    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f, fieldnames=["Timestamp", "Row", "Club Name", "To Email", "Greeting", "Subject", "Result"]
        )
        writer.writeheader()
        writer.writerows(rows)
    return out_path


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Send personalized outreach emails for 'Ready to Send' leads in Just Play Lead Pipeline."
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=int(os.getenv("DAILY_SEND_LIMIT", "20")),
        help="Max emails to send in this run (default: 20 for new inbox warmup; raise to 40-60 later).",
    )
    parser.add_argument(
        "--min-delay",
        type=int,
        default=int(os.getenv("SEND_MIN_DELAY_SECONDS", "25")),
        help="Minimum random delay in seconds between emails (default: 25).",
    )
    parser.add_argument(
        "--max-delay",
        type=int,
        default=int(os.getenv("SEND_MAX_DELAY_SECONDS", "55")),
        help="Maximum random delay in seconds between emails (default: 55).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview rendered personalized emails without sending or modifying Google Sheets.",
    )
    parser.add_argument(
        "--test-to",
        type=str,
        default="",
        help="Send ONE real preview email (using the first Ready-to-Send lead) to this address without marking the sheet row Sent.",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging.")
    args = parser.parse_args()

    _configure_logging(verbose=args.verbose)

    sheet_client = OutreachSheetClient()
    ready_leads = sheet_client.fetch_ready_leads()

    if not ready_leads:
        logger.info("No 'Ready to Send' leads found. Nothing to send today.")
        return 0

    batch = ready_leads[: max(1, args.limit)]

    if args.dry_run:
        print(f"\n=== DRY RUN PREVIEW ({len(batch)} of {len(ready_leads)} Ready-to-Send leads) ===")
        for idx, lead in enumerate(batch, 1):
            em = build_personalized_email(lead)
            print(f"\n--- Email {idx} (Sheet Row {em.row_number}) ---")
            print(f"To     : {em.to_email}")
            print(f"Subject: {em.subject}")
            print(f"\n{em.body.rstrip()}")
        return 0

    gmail_address = os.getenv("GMAIL_ADDRESS", "").strip()
    gmail_app_password = os.getenv("GMAIL_APP_PASSWORD", "").strip().replace(" ", "")
    sender_name = os.getenv("SENDER_DISPLAY_NAME", "Colby | Just Play").strip()
    reply_to = os.getenv("REPLY_TO_EMAIL", "").strip() or gmail_address

    if not gmail_address or not gmail_app_password:
        logger.error(
            "Missing GMAIL_ADDRESS or GMAIL_APP_PASSWORD environment variables.\n"
            "Add both as GitHub Actions secrets (use a 16-character Google App Password)."
        )
        return 2

    if args.test_to.strip():
        sample = build_personalized_email(batch[0])
        logger.info("Sending 1 test preview email (for %s) to %s...", sample.club_name, args.test_to.strip())
        send_via_gmail_smtp(
            gmail_address=gmail_address,
            gmail_app_password=gmail_app_password,
            rendered=sample,
            sender_display_name=sender_name,
            reply_to=reply_to,
            override_to=args.test_to.strip(),
        )
        logger.info("Test preview email sent successfully! Sheet row was NOT modified.")
        return 0

    sent_count = 0
    failed_count = 0
    audit_rows: list[dict[str, str]] = []

    logger.info(
        "Starting live outreach batch: sending up to %d emails from %s (delay %d–%ds).",
        len(batch),
        gmail_address,
        args.min_delay,
        args.max_delay,
    )

    for idx, lead in enumerate(batch, 1):
        rendered = build_personalized_email(lead)
        try:
            send_via_gmail_smtp(
                gmail_address=gmail_address,
                gmail_app_password=gmail_app_password,
                rendered=rendered,
                sender_display_name=sender_name,
                reply_to=reply_to,
            )
            # Mark row as Sent IMMEDIATELY to guarantee zero double-sends
            sheet_client.mark_row_status(rendered.row_number, "Sent")
            sent_count += 1
            logger.info(
                "[%d/%d] SENT -> %s (%s | Row %d | Greeting: %s)",
                idx,
                len(batch),
                rendered.to_email,
                rendered.club_name,
                rendered.row_number,
                rendered.greeting_name,
            )
            audit_rows.append(
                {
                    "Timestamp": datetime.now().isoformat(timespec="seconds"),
                    "Row": str(rendered.row_number),
                    "Club Name": rendered.club_name,
                    "To Email": rendered.to_email,
                    "Greeting": rendered.greeting_name,
                    "Subject": rendered.subject,
                    "Result": "Sent",
                }
            )
        except smtplib.SMTPAuthenticationError as exc:
            logger.error("Gmail SMTP authentication failed (%s). Stopping batch immediately.", exc)
            return 2
        except Exception as exc:
            failed_count += 1
            logger.warning("Failed sending to %s (Row %d): %s", rendered.to_email, rendered.row_number, exc)
            audit_rows.append(
                {
                    "Timestamp": datetime.now().isoformat(timespec="seconds"),
                    "Row": str(rendered.row_number),
                    "Club Name": rendered.club_name,
                    "To Email": rendered.to_email,
                    "Greeting": rendered.greeting_name,
                    "Subject": rendered.subject,
                    "Result": f"Error: {exc}",
                }
            )

        if idx < len(batch):
            pause = random.randint(max(1, args.min_delay), max(args.min_delay, args.max_delay))
            logger.debug("Sleeping %ds before next email...", pause)
            time.sleep(pause)

    audit_path = _append_outreach_audit_csv(audit_rows)
    logger.info(
        "Outreach batch complete: sent=%d, failed=%d, audit=%s",
        sent_count,
        failed_count,
        audit_path,
    )
    return 0 if sent_count > 0 or failed_count == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
