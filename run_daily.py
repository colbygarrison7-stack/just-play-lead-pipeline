#!/usr/bin/env python3
"""Single entry-point runner for the Just Play daily youth sports lead pipeline."""

from __future__ import annotations

import argparse
import csv
import json
import logging
import signal
import sys
import time
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

import schedule

import config
from scraper import LeadRecord, LeadScraper
from sheets_sync import MissingCredentialsError, SheetsSync


def configure_logging(verbose: bool = False) -> logging.Logger:
    log_file = config.LOGS_DIR / "pipeline.log"
    root = logging.getLogger("just_play_pipeline")
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.handlers.clear()

    fmt = logging.Formatter("%(asctime)s | %(levelname)-7s | %(name)s | %(message)s")

    file_handler = RotatingFileHandler(
        log_file, maxBytes=5 * 1024 * 1024, backupCount=7, encoding="utf-8"
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(fmt)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    console_handler.setFormatter(fmt)

    root.addHandler(file_handler)
    root.addHandler(console_handler)
    return root


def save_local_backup(leads: list[LeadRecord], tag: str = "run") -> tuple[Path, Path]:
    """Write every scraped batch to local CSV & JSON backups so no leads are ever lost."""
    ts = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    csv_path = config.OUTPUT_DIR / f"leads_{tag}_{ts}.csv"
    json_path = config.OUTPUT_DIR / f"leads_{tag}_{ts}.json"

    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(config.SHEET_HEADERS)
        for lead in leads:
            writer.writerow(lead.to_sheet_row())

    with json_path.open("w", encoding="utf-8") as f:
        json.dump(
            [
                {**lead.to_dict(), "Source URL": lead.source_url}
                for lead in leads
            ],
            f,
            indent=2,
        )

    return csv_path, json_path


def execute_pipeline_once(
    target_count: int = config.DAILY_LEAD_TARGET,
    dry_run: bool = False,
    state_override: Optional[str] = None,
    sport_filter: str = "both",
    enable_playwright: bool = config.ENABLE_PLAYWRIGHT,
    ignore_domain_cache: bool = False,
    max_retries: int = 2,
) -> int:
    """Execute one full scrape -> deduplicate -> Google Sheets append cycle with retry logic."""
    logger = logging.getLogger("just_play_pipeline.runner")
    logger.info(
        "=== Starting Just Play Lead Pipeline (target=%d, dry_run=%s, state=%s, sport=%s) ===",
        target_count,
        dry_run,
        state_override or "QUEUE_ROTATION",
        sport_filter,
    )

    sync = SheetsSync()
    existing_emails: set[str] = set()

    if not dry_run:
        try:
            existing_emails = sync.get_existing_emails()
        except MissingCredentialsError as exc:
            logger.error("%s", exc)
            return 2
        except Exception as exc:
            logger.exception("Failed to read existing emails from Google Sheets: %s", exc)
            return 1
    else:
        # In dry-run mode, still pull live emails if credentials happen to exist
        if config.GOOGLE_SERVICE_ACCOUNT_FILE.exists() or config.GOOGLE_OAUTH_CLIENT_FILE.exists():
            try:
                existing_emails = sync.get_existing_emails()
            except Exception as exc:
                logger.warning("Dry-run: could not fetch live sheet emails (%s); continuing.", exc)

    last_exc: Optional[Exception] = None
    leads: list[LeadRecord] = []
    flushed_emails: set[str] = set()
    total_appended = 0

    def _flush_state_batch(batch: list[LeadRecord]) -> None:
        nonlocal total_appended
        if dry_run or not batch:
            return
        try:
            stats = sync.append_leads(batch)
            total_appended += stats["appended"]
            for item in batch:
                flushed_emails.add(item.direct_email.strip().lower())
            logger.info(
                "Incremental Sheets flush: appended=%d (running total=%d)",
                stats["appended"],
                total_appended,
            )
        except Exception as exc:
            logger.warning("Incremental flush failed (%s); will retry at end of run.", exc)

    for attempt in range(1, max_retries + 1):
        scraper = LeadScraper(enable_playwright=enable_playwright)
        try:
            leads = scraper.collect_leads(
                target_count=target_count,
                existing_emails=existing_emails | flushed_emails,
                state_override=state_override,
                sport_filter=sport_filter,
                ignore_domain_cache=ignore_domain_cache,
                update_queue=not dry_run,
                on_batch_ready=None if dry_run else _flush_state_batch,
            )
            last_exc = None
            break
        except Exception as exc:
            last_exc = exc
            logger.exception("Scraper attempt %d/%d failed: %s", attempt, max_retries, exc)
            if attempt < max_retries:
                backoff = 5 * attempt
                logger.info("Retrying scrape in %d seconds...", backoff)
                time.sleep(backoff)
        finally:
            scraper.close()

    if last_exc is not None and not leads and total_appended == 0:
        logger.error("Pipeline aborted after %d failed attempts.", max_retries)
        return 1

    tag = "dryrun" if dry_run else "live"
    csv_path, json_path = save_local_backup(leads, tag=tag)
    logger.info("Saved local backup: %s (%d leads)", csv_path, len(leads))
    logger.info("Saved JSON details: %s", json_path)

    if dry_run:
        logger.info("DRY RUN complete — skipped appending to Google Sheets.")
        _print_summary(leads)
        return 0

    remaining_leads = [l for l in leads if l.direct_email.strip().lower() not in flushed_emails]
    if remaining_leads:
        try:
            stats = sync.append_leads(remaining_leads)
            total_appended += stats["appended"]
            logger.info(
                "Final Google Sheets sync: submitted=%d, skipped_duplicates=%d, appended=%d",
                stats["submitted"],
                stats["skipped_duplicates"],
                stats["appended"],
            )
        except Exception as exc:
            logger.exception(
                "Failed to append remaining leads to Google Sheets (%s). Leads are safely backed up at %s",
                exc,
                csv_path,
            )
            return 1

    logger.info("Pipeline complete: total appended to Google Sheets = %d", total_appended)
    _print_summary(leads)
    return 0


def _print_summary(leads: list[LeadRecord]) -> None:
    if not leads:
        print("\nNo verified leads collected in this run.")
        return
    vb = sum(1 for l in leads if l.sport == "Volleyball")
    bb = sum(1 for l in leads if l.sport == "Basketball")
    print(f"\nCollected {len(leads)} verified leads (Volleyball: {vb}, Basketball: {bb}):")
    for idx, l in enumerate(leads, 1):
        print(
            f"  {idx:2d}. [{l.sport[:2].upper()}] {l.club_name} ({l.city_state}) — "
            f"{l.coach_first_name} {l.coach_last_name} ({l.title_role}) <{l.direct_email}>\n"
            f"      Size: {l.team_count_size_note}\n"
            f"      Hook: {l.personalization_hook}"
        )


def run_daemon(
    run_time: str,
    target_count: int,
    sport_filter: str,
    enable_playwright: bool,
) -> int:
    """Built-in daily scheduler loop (default 06:00 AM local time)."""
    logger = logging.getLogger("just_play_pipeline.daemon")
    running = True

    def _handle_stop(signum, _frame):
        nonlocal running
        logger.info("Received signal %s; shutting down 6:00 AM scheduler cleanly.", signum)
        running = False

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    def _job():
        logger.info("Scheduled daily trigger fired at %s", datetime.now().isoformat(timespec="seconds"))
        execute_pipeline_once(
            target_count=target_count,
            dry_run=False,
            sport_filter=sport_filter,
            enable_playwright=enable_playwright,
        )

    schedule.clear()
    schedule.every().day.at(run_time).do(_job)
    logger.info(
        "Daily scheduler daemon active. Scheduled to run every day at %s (target=%d leads).",
        run_time,
        target_count,
    )

    while running:
        schedule.run_pending()
        time.sleep(20)

    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Just Play automated youth sports lead-generation pipeline."
    )
    parser.add_argument(
        "--target",
        type=int,
        default=config.DAILY_LEAD_TARGET,
        help=f"Number of net-new verified leads to collect (default: {config.DAILY_LEAD_TARGET}). Use --target 10 for a test batch.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Scrape & verify leads and save locally to output/, without modifying Google Sheets or states_queue.json.",
    )
    parser.add_argument(
        "--verify-sheets",
        action="store_true",
        help="Verify Google Sheets credentials, sheet access, headers, and existing email count, then exit.",
    )
    parser.add_argument(
        "--state",
        type=str,
        default=None,
        help="Optional 2-letter state code override (e.g., WA, WI, TX) instead of rotating through states_queue.json.",
    )
    parser.add_argument(
        "--sport",
        choices=["both", "volleyball", "basketball"],
        default="both",
        help="Target sport(s) to scrape (default: both).",
    )
    parser.add_argument(
        "--no-playwright",
        action="store_true",
        help="Disable Playwright headless Chrome fallback (faster, requests/BeautifulSoup only).",
    )
    parser.add_argument(
        "--ignore-cache",
        action="store_true",
        help="Ignore output/seen_domains.json cache (useful when re-testing a state).",
    )
    parser.add_argument(
        "--daemon",
        action="store_true",
        help=f"Run continuously as a background scheduler triggering every day at {config.DAILY_RUN_TIME}.",
    )
    parser.add_argument(
        "--time",
        type=str,
        default=config.DAILY_RUN_TIME,
        help=f"Daily run time in HH:MM 24h format when using --daemon (default: {config.DAILY_RUN_TIME}).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable verbose debug logging.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    configure_logging(verbose=args.verbose)

    if args.verify_sheets:
        sync = SheetsSync()
        try:
            info = sync.verify_connection()
        except Exception as exc:
            print(f"[ERROR] Google Sheets verification failed:\n{exc}", file=sys.stderr)
            return 1
        print("[OK] Google Sheets connection verified!")
        print(f"  Spreadsheet ID : {info['spreadsheet_id']}")
        print(f"  Worksheet      : {info['worksheet_title']}")
        print(f"  Headers        : {info['headers_found']}")
        print(f"  Missing Headers: {info['missing_headers'] or 'None'}")
        print(f"  Existing Emails: {info['existing_email_count']}")
        return 0

    enable_pw = config.ENABLE_PLAYWRIGHT and not args.no_playwright

    if args.daemon:
        return run_daemon(
            run_time=args.time,
            target_count=args.target,
            sport_filter=args.sport,
            enable_playwright=enable_pw,
        )

    return execute_pipeline_once(
        target_count=args.target,
        dry_run=args.dry_run,
        state_override=args.state,
        sport_filter=args.sport,
        enable_playwright=enable_pw,
        ignore_domain_cache=args.ignore_cache,
    )


if __name__ == "__main__":
    raise SystemExit(main())
