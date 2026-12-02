"""Centralized configuration for the Just Play youth sports lead-generation pipeline."""

from __future__ import annotations

import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

# Directories
CREDENTIALS_DIR = BASE_DIR / "credentials"
LOGS_DIR = BASE_DIR / "logs"
OUTPUT_DIR = BASE_DIR / "output"
STATES_QUEUE_PATH = BASE_DIR / "states_queue.json"
SEEN_DOMAINS_PATH = OUTPUT_DIR / "seen_domains.json"

for _d in (CREDENTIALS_DIR, LOGS_DIR, OUTPUT_DIR):
    _d.mkdir(parents=True, exist_ok=True)

# Google Sheets settings
GOOGLE_SHEET_ID = os.getenv(
    "GOOGLE_SHEET_ID",
    "1ZVhG3SoyXRK6X0WooUTs6mifsCXhiN23n94UAanzvMQ",
).strip()
GOOGLE_WORKSHEET_NAME = os.getenv("GOOGLE_WORKSHEET_NAME", "Just Play Lead Pipeline").strip()

GOOGLE_SERVICE_ACCOUNT_FILE = BASE_DIR / os.getenv(
    "GOOGLE_SERVICE_ACCOUNT_FILE", "credentials/service_account.json"
)
GOOGLE_OAUTH_CLIENT_FILE = BASE_DIR / os.getenv(
    "GOOGLE_OAUTH_CLIENT_FILE", "credentials/oauth_client.json"
)
GOOGLE_OAUTH_TOKEN_FILE = BASE_DIR / os.getenv(
    "GOOGLE_OAUTH_TOKEN_FILE", "credentials/token.json"
)

# Exact required column headers in "Just Play Lead Pipeline"
SHEET_HEADERS = [
    "Date Added",
    "Club Name",
    "Sport",
    "City/State",
    "Coach First Name",
    "Coach Last Name",
    "Title/Role",
    "Direct Email",
    "Team Count / Size Note",
    "Personalization Hook",
    "Outreach Status",
]

DEFAULT_OUTREACH_STATUS = "Ready to Send"

# Scraping & runtime defaults
DAILY_LEAD_TARGET = int(os.getenv("DAILY_LEAD_TARGET", "60"))
DAILY_RUN_TIME = os.getenv("DAILY_RUN_TIME", "06:00")
REQUEST_DELAY_SECONDS = float(os.getenv("REQUEST_DELAY_SECONDS", "0.5"))
REQUEST_TIMEOUT_SECONDS = int(os.getenv("REQUEST_TIMEOUT_SECONDS", "12"))
ENABLE_PLAYWRIGHT = os.getenv("ENABLE_PLAYWRIGHT", "true").lower() in {"1", "true", "yes"}
CHROME_EXECUTABLE_PATH = os.getenv("CHROME_EXECUTABLE_PATH", "/usr/bin/google-chrome")

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

# ICP Club Size Constraints
MIN_TEAMS = 2
MAX_TEAMS = 15
MEGA_CLUB_TEAM_THRESHOLD = 30

# Programmatic exclusion keywords (case-insensitive)
EXCLUDED_MEGA_CLUB_TITLES = [
    "director of operations",
    "chief financial officer",
    "cfo",
    "bookkeeper",
    "bookkeeping",
    "controller",
    "vp of operations",
    "vice president of operations",
    "chief operating officer",
    "coo",
    "finance director",
    "director of finance",
    "accounting manager",
    "accounts payable",
    "human resources director",
    "hr director",
]

EXCLUDED_PUBLIC_SCHOOL_SIGNALS = [
    ".k12.",
    "public school",
    "public schools",
    "school district",
    "unified school",
    "independent school district",
    " isd",
    "high school athletics",
    "middle school athletics",
    "school board",
    "interscholastic",
]

EXCLUDED_REC_LEAGUE_SIGNALS = [
    "parks and recreation",
    "parks & recreation",
    "parks & rec",
    "parks and rec",
    "city recreation",
    "county recreation",
    "recreation department",
    "department of recreation",
    "municipal recreation",
    "free rec league",
    "free city league",
    "city of ",
    "town of ",
    "village of ",
    "ymca",
    "ywca",
    "boys & girls club",
    "boys and girls club",
    "community center",
    "community association",
    "recreation center",
    "recreation district",
    "rec center",
    "jcc ",
    "jewish community center",
    "salvation army",
    "upward sports",
    "church league",
]

# Non-club domains to ignore when extracting external links from directories
IGNORED_EXTERNAL_DOMAINS = {
    "facebook.com",
    "instagram.com",
    "twitter.com",
    "x.com",
    "youtube.com",
    "youtu.be",
    "tiktok.com",
    "linkedin.com",
    "pinterest.com",
    "vimeo.com",
    "zoom.us",
    "us06web.zoom.us",
    "us02web.zoom.us",
    "google.com",
    "maps.google.com",
    "docs.google.com",
    "forms.gle",
    "drive.google.com",
    "apple.com",
    "apps.apple.com",
    "play.google.com",
    "amazon.com",
    "bkstr.com",
    "usavolleyball.org",
    "usavregions.org",
    "aausports.org",
    "jvavolleyball.org",
    "advancedeventsystems.com",
    "sportsengine.com",
    "user.sportsengine.com",
    "help.sportsengine.com",
    "sportngin.com",
    "travelteamfinder.com",
    "wistia.com",
    "fast.wistia.com",
    "safesport.org",
    "uscenterforsafesport.org",
    "ncaa.org",
    "nfhs.org",
    "hudl.com",
    "ballertv.com",
    "maxpreps.com",
    "stripe.com",
    "paypal.com",
    "venmo.com",
    "eventbrite.com",
    "mailchimp.com",
    "constantcontact.com",
    "wix.com",
    "squarespace.com",
    "wordpress.org",
    "godaddy.com",
}

# Generic local-parts that are strictly discarded unless paired directly with the coach's full name
CONDITIONAL_GENERIC_PREFIXES = {"info", "admin"}

# Generic local-parts that are ALWAYS discarded
ALWAYS_DISCARD_EMAIL_PREFIXES = {
    "noreply",
    "no-reply",
    "donotreply",
    "do-not-reply",
    "support",
    "help",
    "webmaster",
    "postmaster",
    "hostmaster",
    "billing",
    "accounts",
    "accounting",
    "finance",
    "registrar",
    "registration",
    "registrations",
    "sales",
    "marketing",
    "media",
    "press",
    "privacy",
    "legal",
    "abuse",
    "security",
    "careers",
    "jobs",
    "hr",
    "unsubscribe",
    "mailer-daemon",
    "contact",
    "contactus",
    "contact-us",
    "hello",
    "office",
    "general",
    "inquiries",
    "inquiry",
    "questions",
    "staff",
    "board",
    "secretary",
    "treasurer",
    "newsletter",
    "events",
    "tournaments",
    "tryouts",
    "payments",
    "fees",
    "uniforms",
    "apparel",
    "sponsors",
    "sponsorship",
    "donations",
    "volunteer",
    "volunteers",
    "referees",
    "officials",
    "schedule",
    "scheduling",
    "gym",
    "facilities",
    "team",
    "teams",
    "club",
    "clubs",
    "basketball",
    "volleyball",
    "hoops",
    "athletics",
    "sports",
}

# Email domains that belong to website builders / trackers / SaaS platforms, never club coaches
INVALID_EMAIL_DOMAINS = {
    "example.com",
    "example.org",
    "domain.com",
    "email.com",
    "yoursite.com",
    "yourdomain.com",
    "sentry.io",
    "sentry-next.wixpress.com",
    "wixpress.com",
    "wix.com",
    "squarespace.com",
    "sportsengine.com",
    "sportngin.com",
    "leagueapps.com",
    "teamsnap.com",
    "demosphere.com",
    "bluesombrero.com",
    "stack.com",
    "stacksports.com",
    "godaddy.com",
    "wordpress.com",
    "wordpress.org",
    "weebly.com",
    "shopify.com",
    "mailchimp.com",
    "constantcontact.com",
    "google.com",
    "gstatic.com",
    "w3.org",
    "schema.org",
    "cloudflare.com",
    "usavolleyball.org",
    "aausports.org",
    "travelteamfinder.com",
}
