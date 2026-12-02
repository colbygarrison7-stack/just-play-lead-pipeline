# Just Play Youth Sports Lead-Generation Pipeline

Automated Python pipeline that discovers, qualifies, deduplicates, and appends **60 verified youth sports club leads per day** (USAV Volleyball + AAU/Travel Basketball) into the **Just Play Lead Pipeline** Google Sheet (`1UUVw_WLE6L_Zm4gZt3xVXJw7TLb7iuGcIeEh19oOifI`).

## Project Structure

- `config.py` — Sheet ID, exact 11-column schema, ICP exclusion rules, and runtime settings
- `states_queue.json` — All 50 U.S. states mapped to official USAV regional club directories & AAU/travel basketball state directories, with automatic daily rotation
- `filters.py` — Programmatic ICP filtering (2–15 team clubs; excludes mega-clubs 30+ teams or sites listing Director of Operations/CFO/Bookkeeper, public schools, and free city rec leagues), strict on-site email validation (`mailto:` + regex, zero guessing, generic `info@`/`admin@` only if paired directly with the coach's full name), and grounded personalization hook extraction
- `scraper.py` — Multi-source directory crawlers + club website analyzer (`requests`/`BeautifulSoup` with headless Chrome Playwright fallback)
- `sheets_sync.py` — `gspread` integration with full existing-email deduplication and exact header mapping
- `run_daily.py` — Single entry point with rotating logs, retry logic, local CSV/JSON backups, test batch mode, and 6:00 AM daily daemon mode
- `setup_schedule.sh` — Configures daily 6:00 AM scheduling via `cron` or background daemon

## Step 1: Drop In Your Google Cloud Service Account Key

1. In [Google Cloud Console](https://console.cloud.google.com/), select or create a project.
2. Enable the **Google Sheets API** and **Google Drive API** under *APIs & Services → Library*.
3. Go to *IAM & Admin → Service Accounts → Create Service Account* (e.g., `just-play-lead-bot`).
4. Open the created service account → *Keys → Add Key → Create new key → JSON*.
5. Save the downloaded JSON file to:
   ```text
   /home/antigravity/just-play-lead-pipeline/credentials/service_account.json
   ```
6. Open your Google Sheet (**Just Play Lead Pipeline**) and click **Share** → paste the `client_email` address from inside `service_account.json` (e.g. `just-play-lead-bot@your-project.iam.gserviceaccount.com`) and grant **Editor** access.

## Step 2: Verify Google Sheets Connection

```bash
/home/antigravity/just-play-lead-pipeline/.venv/bin/python3 \
  /home/antigravity/just-play-lead-pipeline/run_daily.py --verify-sheets
```

## Step 3: Run a 10-Lead Test Batch

Dry-run first (saves locally to `output/` without writing to Google Sheets):
```bash
/home/antigravity/just-play-lead-pipeline/.venv/bin/python3 \
  /home/antigravity/just-play-lead-pipeline/run_daily.py --target 10 --dry-run
```

Live 10-lead test batch into **Just Play Lead Pipeline**:
```bash
/home/antigravity/just-play-lead-pipeline/.venv/bin/python3 \
  /home/antigravity/just-play-lead-pipeline/run_daily.py --target 10
```

## Step 4: Activate Daily 6:00 AM Schedule

```bash
# Option A: Standard cron (if crontab is installed)
./setup_schedule.sh install

# Option B: Built-in background 6:00 AM Python scheduler daemon
./setup_schedule.sh daemon-start
./setup_schedule.sh status
```
