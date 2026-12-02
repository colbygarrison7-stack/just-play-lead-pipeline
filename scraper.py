"""Youth sports club lead scraper for USAV Volleyball and AAU/Travel Basketball."""

from __future__ import annotations

import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

import config
from filters import (
    check_directory_level_exclusions,
    evaluate_club,
    extract_domain,
    normalize_whitespace,
)

logger = logging.getLogger("just_play_pipeline.scraper")

US_STATE_CODES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA",
    "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD",
    "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
    "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC",
    "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
}

CAPTCHA_MARKERS = (
    "cf-turnstile",
    "g-recaptcha",
    "h-captcha",
    "verify you are human",
    "checking your browser before accessing",
    "just a moment...",
    "access denied | cloudflare",
    "attention required! | cloudflare",
)

CITY_STATE_RE = re.compile(
    r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2}),\s*(" + "|".join(sorted(US_STATE_CODES)) + r")\b"
)

CLUB_SUBPAGE_PRIORITIES = [
    ("staff", 1),
    ("coach", 1),
    ("director", 1),
    ("leadership", 1),
    ("contact", 1),
    ("about", 2),
    ("who-we-are", 2),
    ("our-team", 2),
    ("our-club", 2),
    ("tryout", 3),
    ("teams", 3),
    ("program", 4),
    ("register", 4),
    ("registration", 4),
    ("fees", 4),
    ("tuition", 4),
    ("news", 5),
    ("schedule", 5),
]


@dataclass
class ClubCandidate:
    club_name: str
    sport: str  # "Volleyball" or "Basketball"
    website_url: str
    city: str = ""
    state_code: str = ""
    source_directory: str = ""
    directory_divisions: list[str] = field(default_factory=list)


@dataclass
class LeadRecord:
    date_added: str
    club_name: str
    sport: str
    city_state: str
    coach_first_name: str
    coach_last_name: str
    title_role: str
    direct_email: str
    team_count_size_note: str
    personalization_hook: str
    outreach_status: str = config.DEFAULT_OUTREACH_STATUS
    source_url: str = ""

    def to_sheet_row(self) -> list[str]:
        """Return values in exact SHEET_HEADERS column order."""
        return [
            self.date_added,
            self.club_name,
            self.sport,
            self.city_state,
            self.coach_first_name,
            self.coach_last_name,
            self.title_role,
            self.direct_email,
            self.team_count_size_note,
            self.personalization_hook,
            self.outreach_status,
        ]

    def to_dict(self) -> dict[str, str]:
        return dict(zip(config.SHEET_HEADERS, self.to_sheet_row()))


class HttpClient:
    """Polite HTTP fetcher using requests first with optional headless Chrome fallback."""

    def __init__(self, enable_playwright: bool = config.ENABLE_PLAYWRIGHT):
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": config.USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            }
        )
        self.enable_playwright = enable_playwright
        self._playwright = None
        self._browser = None
        self._last_req_ts = 0.0

    def close(self) -> None:
        self.session.close()
        if self._browser is not None:
            try:
                self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception:
                pass
            self._playwright = None

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_req_ts
        if elapsed < config.REQUEST_DELAY_SECONDS:
            time.sleep(config.REQUEST_DELAY_SECONDS - elapsed)
        self._last_req_ts = time.monotonic()

    def _get_requests(self, url: str) -> Optional[tuple[str, str]]:
        self._throttle()
        resp = self.session.get(
            url,
            timeout=(5, min(8, config.REQUEST_TIMEOUT_SECONDS)),
            allow_redirects=True,
        )
        if resp.status_code >= 400:
            logger.debug("HTTP %s for %s", resp.status_code, url)
            return None
        ctype = resp.headers.get("Content-Type", "").lower()
        if ctype and "html" not in ctype and "xml" not in ctype and "text" not in ctype:
            return None
        return resp.url, resp.text

    def _ensure_browser(self):
        if self._browser is not None:
            return self._browser
        if not self.enable_playwright:
            return None
        try:
            from playwright.sync_api import sync_playwright

            self._playwright = sync_playwright().start()
            launch_kwargs = {"headless": True, "args": ["--no-sandbox", "--disable-dev-shm-usage"]}
            if Path(config.CHROME_EXECUTABLE_PATH).exists():
                launch_kwargs["executable_path"] = config.CHROME_EXECUTABLE_PATH
            self._browser = self._playwright.chromium.launch(**launch_kwargs)
            logger.info("Initialized Playwright headless Chrome fallback.")
            return self._browser
        except Exception as exc:
            logger.warning("Playwright unavailable (%s); continuing with requests only.", exc)
            self.enable_playwright = False
            return None

    def _get_playwright(self, url: str) -> Optional[tuple[str, str]]:
        browser = self._ensure_browser()
        if browser is None:
            return None
        context = None
        try:
            context = browser.new_context(user_agent=config.USER_AGENT)
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=9000)
            page.wait_for_timeout(1200)
            final_url = page.url
            html_content = page.content()
            context.close()
            return final_url, html_content
        except Exception as exc:
            logger.debug("Playwright fetch failed for %s: %s", url, exc)
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass
            return None

    @staticmethod
    def _has_bot_gate(html_text: str) -> bool:
        low = html_text[:12000].lower()
        return any(marker in low for marker in CAPTCHA_MARKERS)

    @staticmethod
    def _looks_js_sparse(html_text: str) -> bool:
        soup = BeautifulSoup(html_text, "lxml")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        visible = normalize_whitespace(soup.get_text(" ", strip=True))
        if len(visible) < 220:
            return True
        low = html_text.lower()
        if len(visible) < 500 and any(
            sig in low for sig in ("wix.com", "wixstatic", "__next_data__", "ng-app", "data-reactroot")
        ):
            return True
        return False

    def fetch_soup(
        self, url: str, allow_playwright: bool = False
    ) -> Optional[tuple[str, BeautifulSoup]]:
        try:
            res = self._get_requests(url)
        except Exception as exc:
            logger.debug("Request error for %s: %s", url, exc)
            return None

        if res is None:
            return None

        final_url, html_text = res
        if self._has_bot_gate(html_text):
            logger.info("Skipping bot-gated/CAPTCHA URL: %s", url)
            return None
        if allow_playwright and self._looks_js_sparse(html_text):
            pw_res = self._get_playwright(url)
            if pw_res is not None:
                pw_url, pw_html = pw_res
                if not self._has_bot_gate(pw_html):
                    return pw_url, BeautifulSoup(pw_html, "lxml")
        return final_url, BeautifulSoup(html_text, "lxml")


def _is_valid_club_url(url: str, source_domain: str = "") -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return False
    parsed = urlparse(url)
    domain = extract_domain(url)
    if not domain or "." not in domain:
        return False
    if source_domain and (domain == source_domain or domain.endswith("." + source_domain)):
        return False
    if domain in config.IGNORED_EXTERNAL_DOMAINS:
        return False
    if any(domain.endswith("." + bad) for bad in config.IGNORED_EXTERNAL_DOMAINS):
        return False
    path_low = parsed.path.lower()
    if any(path_low.endswith(ext) for ext in (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".jpg", ".png", ".zip")):
        return False
    return True


CITY_PREFIX_NOISE = {
    "basketball", "volleyball", "club", "clubs", "academy", "sports", "youth",
    "elite", "travel", "hoops", "select", "team", "teams", "junior", "juniors",
    "aau", "usav", "boys", "girls", "location", "serving", "in", "near", "at",
    "based", "from", "of", "the", "and", "inc", "llc", "corp", "training",
    "athletics", "association", "program", "ballers", "hoopers", "blaze", "future",
}


def _clean_city_name(raw_city: str, club_name: str = "") -> str:
    tokens = normalize_whitespace(raw_city).split()
    club_tokens = set(re.findall(r"[a-z]+", club_name.lower())) if club_name else set()
    while len(tokens) > 1:
        head = tokens[0].lower().strip(",.-:")
        if head in CITY_PREFIX_NOISE or (head in club_tokens and head not in {"new", "san", "los", "las", "fort", "saint", "st", "mount", "lake", "west", "east", "north", "south"}):
            tokens.pop(0)
        else:
            break
    cleaned = " ".join(tokens).strip(" ,.-:")
    if cleaned.lower() in CITY_PREFIX_NOISE:
        return ""
    return cleaned


def _clean_club_name(name: str, fallback_url: str = "") -> str:
    name = normalize_whitespace(re.sub(r"\s*[\|•–—-]\s*(Home|Welcome|Official Site).*$", "", name, flags=re.I))
    name = name.strip(" |-–—:")
    if len(name) < 3 or name.lower() in {"website", "click here", "visit site", "link", "home"}:
        domain = extract_domain(fallback_url)
        root = domain.split(".")[0] if domain else "Youth Club"
        return root.replace("-", " ").replace("_", " ").title()
    return name[:100]


def discover_usav_volleyball_clubs(
    client: HttpClient,
    state_entry: dict,
    max_candidates: int = 80,
) -> list[ClubCandidate]:
    """Discover youth volleyball clubs from the state's official USAV regional directories."""
    state_code = state_entry["code"].upper()
    candidates: list[ClubCandidate] = []
    seen_domains: set[str] = set()
    urls_to_check: list[str] = list(state_entry.get("usav_directory_urls", []))
    visited_dir_urls: set[str] = set()

    idx = 0
    while idx < len(urls_to_check) and len(candidates) < max_candidates:
        dir_url = urls_to_check[idx]
        idx += 1
        if dir_url in visited_dir_urls:
            continue
        visited_dir_urls.add(dir_url)

        logger.info("[Volleyball/%s] Scanning USAV directory: %s", state_code, dir_url)
        fetched = client.fetch_soup(dir_url, allow_playwright=True)
        if not fetched:
            continue
        final_url, soup = fetched
        source_domain = extract_domain(final_url)

        # If this looks like a regional homepage, discover internal club-directory subpages
        if urlparse(final_url).path.strip("/") in {"", "index.php", "home"}:
            for a in soup.find_all("a", href=True):
                label = normalize_whitespace(a.get_text(" ", strip=True)).lower()
                href = urljoin(final_url, a["href"])
                if extract_domain(href) != source_domain:
                    continue
                if any(
                    kw in (label + " " + href.lower())
                    for kw in ("club-directory", "club_directory", "find-a-club", "junior-clubs", "clubs", "club-list")
                ):
                    if href not in visited_dir_urls and href not in urls_to_check and len(urls_to_check) < 6:
                        urls_to_check.append(href)

        # Strategy A: Parse structured HTML tables (e.g., Evergreen Region)
        for tr in soup.find_all("tr"):
            cells = [normalize_whitespace(td.get_text(" ", strip=True)) for td in tr.find_all(["td", "th"])]
            if len(cells) < 2:
                continue
            row_text = " ".join(cells)
            # If table explicitly specifies a state column, respect target state
            row_states = [c.upper() for c in cells if len(c) == 2 and c.upper() in US_STATE_CODES]
            if row_states and state_code not in row_states:
                continue
            # Skip inactive or adult-only rows
            if "inactive" in row_text.lower() or ("adult" in row_text.lower() and "junior" not in row_text.lower()):
                continue

            ext_links = [
                a["href"].strip()
                for a in tr.find_all("a", href=True)
                if _is_valid_club_url(a["href"].strip(), source_domain)
            ]
            if not ext_links:
                continue
            club_url = ext_links[0]
            club_domain = extract_domain(club_url)
            if club_domain in seen_domains:
                continue

            # Heuristic: club name is usually the longest non-status, non-URL cell
            club_name = ""
            city = ""
            divisions: list[str] = []
            for cell in cells:
                c_low = cell.lower()
                if c_low in {"active", "inactive", "pending", state_code.lower()}:
                    continue
                if cell.startswith("http") or "@" in cell:
                    continue
                if re.search(r"\b(?:u1[0-8]|1[0-8]u)\b", c_low):
                    divisions.append(cell)
                    continue
                if not club_name and len(cell) >= 3:
                    club_name = cell
                elif not city and re.match(r"^[A-Za-z .'-]{2,30}$", cell) and "junior" not in c_low and "girls" not in c_low and "boys" not in c_low:
                    city = cell.title()

            club_name = _clean_club_name(club_name, club_url)
            if check_directory_level_exclusions(club_name, club_url):
                continue

            seen_domains.add(club_domain)
            candidates.append(
                ClubCandidate(
                    club_name=club_name,
                    sport="Volleyball",
                    website_url=club_url,
                    city=city,
                    state_code=state_code,
                    source_directory=final_url,
                    directory_divisions=divisions,
                )
            )
            if len(candidates) >= max_candidates:
                break

        # Strategy B: Parse external club links in lists/cards/paragraphs (e.g., Badger Region)
        if len(candidates) < max_candidates:
            for a in soup.find_all("a", href=True):
                href = a["href"].strip()
                if not _is_valid_club_url(href, source_domain):
                    continue
                club_domain = extract_domain(href)
                if club_domain in seen_domains:
                    continue

                anchor_text = normalize_whitespace(a.get_text(" ", strip=True))
                parent_text = normalize_whitespace(a.parent.get_text(" ", strip=True)) if a.parent else ""
                combined_hint = f"{anchor_text} {club_domain} {parent_text}".lower()

                # Make sure the external link actually looks like a volleyball club/org
                if not any(
                    k in combined_hint
                    for k in ("vbc", "volley", "vb", "club", "junior", "jrs", "spike", "elite", "select", "athletic", "sports")
                ):
                    continue

                club_name = _clean_club_name(
                    anchor_text if not anchor_text.lower().startswith(("http", "www.")) else "",
                    href,
                )
                if check_directory_level_exclusions(club_name, href):
                    continue

                city = ""
                m_cs = CITY_STATE_RE.search(parent_text)
                if m_cs and m_cs.group(2) == state_code:
                    city = _clean_city_name(m_cs.group(1))

                seen_domains.add(club_domain)
                candidates.append(
                    ClubCandidate(
                        club_name=club_name,
                        sport="Volleyball",
                        website_url=href,
                        city=city,
                        state_code=state_code,
                        source_directory=final_url,
                    )
                )
                if len(candidates) >= max_candidates:
                    break

    logger.info("[Volleyball/%s] Discovered %d candidate clubs.", state_code, len(candidates))
    return candidates


def discover_basketball_clubs(
    client: HttpClient,
    state_entry: dict,
    max_candidates: int = 80,
    max_pages: int = 4,
) -> tuple[list[ClubCandidate], int]:
    """Discover youth AAU/travel basketball clubs from TravelTeamFinder state directories."""
    state_code = state_entry["code"].upper()
    base_urls = state_entry.get("basketball_directory_urls", [])
    if not base_urls:
        return [], state_entry.get("last_basketball_page", 0)

    base_url = base_urls[0]
    start_page = int(state_entry.get("last_basketball_page", 0)) + 1
    candidates: list[ClubCandidate] = []
    seen_domains: set[str] = set()
    seen_team_slugs: set[str] = set()
    last_page_scraped = start_page - 1

    for offset in range(max_pages):
        if len(candidates) >= max_candidates:
            break
        page_num = start_page + offset
        page_url = base_url if page_num == 1 else f"{base_url}?page={page_num}"
        logger.info("[Basketball/%s] Scanning directory page %d: %s", state_code, page_num, page_url)

        fetched = client.fetch_soup(page_url, allow_playwright=False)
        if not fetched:
            break
        _, soup = fetched

        team_links: list[tuple[str, str, str]] = []
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not href.startswith("/teams/") or "/state/" in href or href in {"/teams", "/teams/"}:
                continue
            if href in seen_team_slugs:
                continue
            seen_team_slugs.add(href)

            card_text = normalize_whitespace(a.get_text(" ", strip=True))
            # Extract likely club name (before city/state or bullet separators)
            h_tag = a.find(["h2", "h3", "h4"])
            raw_name = normalize_whitespace(h_tag.get_text(" ", strip=True)) if h_tag else card_text
            raw_name = re.split(r"\s*[•·|]\s*", raw_name)[0].strip()

            # Pre-filter YMCAs, Parks & Rec, Boys & Girls Clubs, Public Schools immediately!
            if check_directory_level_exclusions(raw_name):
                logger.debug("Pre-excluded basketball listing: %s", raw_name)
                continue

            city = ""
            for child in a.find_all(["span", "p", "div"]):
                ct = normalize_whitespace(child.get_text(" ", strip=True))
                if len(ct) <= 45 and f", {state_code}" in ct:
                    m_cs = CITY_STATE_RE.search(ct)
                    if m_cs:
                        city = _clean_city_name(m_cs.group(1), club_name=raw_name)
                        break
            if not city:
                remainder = card_text.replace(raw_name, " ", 1)
                m_cs = CITY_STATE_RE.search(remainder)
                if m_cs:
                    city = _clean_city_name(m_cs.group(1), club_name=raw_name)

            team_links.append((urljoin("https://www.travelteamfinder.com", href), raw_name, city))

        if not team_links:
            if offset == 0 and start_page > 1:
                # Wrapped past last page of this state — reset to page 1 next cycle
                last_page_scraped = 0
            break

        last_page_scraped = page_num

        def _fetch_ttf_detail(item: tuple[str, str, str]) -> Optional[ClubCandidate]:
            detail_url, raw_name, city = item
            local_client = HttpClient(enable_playwright=False)
            try:
                detail_fetched = local_client.fetch_soup(detail_url, allow_playwright=False)
            finally:
                local_client.close()
            if not detail_fetched:
                return None
            _, dsoup = detail_fetched

            h1 = dsoup.find("h1")
            club_name = _clean_club_name(h1.get_text(" ", strip=True) if h1 else raw_name)
            if check_directory_level_exclusions(club_name):
                return None

            if not city:
                for el in dsoup.find_all(["span", "p", "div"]):
                    et = normalize_whitespace(el.get_text(" ", strip=True))
                    if len(et) <= 45 and f", {state_code}" in et:
                        m_cs = CITY_STATE_RE.search(et)
                        if m_cs and m_cs.group(2) == state_code:
                            city = _clean_city_name(m_cs.group(1), club_name=club_name)
                            break

            website_url = ""
            for a_tag in dsoup.find_all("a", href=True):
                href_val = a_tag["href"].strip()
                if _is_valid_club_url(href_val, "travelteamfinder.com"):
                    website_url = href_val
                    break

            if not website_url:
                return None
            if check_directory_level_exclusions(club_name, website_url):
                return None

            return ClubCandidate(
                club_name=club_name,
                sport="Basketball",
                website_url=website_url,
                city=city,
                state_code=state_code,
                source_directory=detail_url,
            )

        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(_fetch_ttf_detail, item) for item in team_links]
            for fut in as_completed(futures):
                if len(candidates) >= max_candidates:
                    break
                cand = fut.result()
                if cand is None:
                    continue
                club_domain = extract_domain(cand.website_url)
                if club_domain in seen_domains:
                    continue
                seen_domains.add(club_domain)
                candidates.append(cand)

    logger.info("[Basketball/%s] Discovered %d candidate clubs.", state_code, len(candidates))
    return candidates, last_page_scraped


def _discover_internal_pages(base_url: str, soup: BeautifulSoup, max_subpages: int = 5) -> list[str]:
    base_domain = extract_domain(base_url)
    scored: list[tuple[int, str]] = []
    seen: set[str] = {base_url.rstrip("/")}

    for a in soup.find_all("a", href=True):
        href_raw = a["href"].strip()
        if href_raw.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        full_url = urljoin(base_url, href_raw).split("#", 1)[0]
        if not full_url.startswith(("http://", "https://")):
            continue
        if extract_domain(full_url) != base_domain:
            continue
        norm = full_url.rstrip("/")
        if norm in seen:
            continue
        path_low = urlparse(full_url).path.lower()
        if any(path_low.endswith(ext) for ext in (".pdf", ".jpg", ".jpeg", ".png", ".gif", ".zip", ".docx")):
            continue

        label_low = normalize_whitespace(a.get_text(" ", strip=True)).lower()
        haystack = f"{path_low} {label_low}"
        best_prio = None
        for keyword, prio in CLUB_SUBPAGE_PRIORITIES:
            if keyword in haystack:
                best_prio = prio if best_prio is None else min(best_prio, prio)
        if best_prio is not None:
            seen.add(norm)
            scored.append((best_prio, full_url))

    scored.sort(key=lambda x: x[0])
    return [u for _, u in scored[:max_subpages]]


def crawl_and_verify_club(
    client: HttpClient,
    candidate: ClubCandidate,
) -> Optional[LeadRecord]:
    """Crawl a single club's official website and validate against all ICP & email rules."""
    home = client.fetch_soup(candidate.website_url, allow_playwright=True)
    if not home:
        logger.debug("Unreachable club site: %s (%s)", candidate.club_name, candidate.website_url)
        return None

    final_home_url, home_soup = home
    pages_soups: dict[str, BeautifulSoup] = {final_home_url: home_soup}

    # Discover and fetch high-signal internal pages (staff, coaches, contact, about, tryouts, teams)
    subpages = _discover_internal_pages(final_home_url, home_soup, max_subpages=5)
    for sub_url in subpages:
        sub = client.fetch_soup(sub_url, allow_playwright=False)
        if sub:
            pages_soups[sub[0]] = sub[1]

    # Run full ICP & strict email evaluation
    evaluation = evaluate_club(
        club_name=candidate.club_name,
        sport=candidate.sport,
        base_url=final_home_url,
        pages_soups=pages_soups,
        directory_divisions=candidate.directory_divisions,
    )

    if not evaluation.accepted or evaluation.contact is None:
        logger.debug(
            "Rejected %s (%s): %s",
            candidate.club_name,
            final_home_url,
            evaluation.rejection_reason,
        )
        return None

    # Resolve City/State if missing from directory
    city = candidate.city
    if not city:
        for soup in pages_soups.values():
            m_cs = CITY_STATE_RE.search(soup.get_text(" ", strip=True))
            if m_cs and (not candidate.state_code or m_cs.group(2) == candidate.state_code):
                city = _clean_city_name(m_cs.group(1))
                break

    city_state = f"{city}, {candidate.state_code}" if city else candidate.state_code

    # Clean up club name from homepage title if directory name looked like a bare domain
    club_name = candidate.club_name
    if "." in club_name and home_soup.title and home_soup.title.string:
        better = _clean_club_name(home_soup.title.string, final_home_url)
        if 3 <= len(better) <= 80:
            club_name = better

    c = evaluation.contact
    return LeadRecord(
        date_added=date.today().isoformat(),
        club_name=club_name,
        sport=candidate.sport,
        city_state=city_state,
        coach_first_name=c.first_name,
        coach_last_name=c.last_name,
        title_role=c.title_role,
        direct_email=c.email,
        team_count_size_note=evaluation.size_note,
        personalization_hook=evaluation.personalization_hook,
        outreach_status=config.DEFAULT_OUTREACH_STATUS,
        source_url=final_home_url,
    )


class StateQueueManager:
    """Manages atomic state rotation persisted in states_queue.json."""

    def __init__(self, queue_path: Path = config.STATES_QUEUE_PATH):
        self.queue_path = queue_path
        self.data = self._load()

    def _load(self) -> dict:
        with self.queue_path.open("r", encoding="utf-8") as f:
            return json.load(f)

    def save(self) -> None:
        tmp = self.queue_path.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=2)
        tmp.replace(self.queue_path)

    def get_ordered_states(self, state_override: Optional[str] = None) -> list[tuple[int, dict]]:
        states = self.data["states"]
        if state_override:
            code = state_override.strip().upper()
            for idx, st in enumerate(states):
                if st["code"].upper() == code or st["name"].upper() == code:
                    return [(idx, st)]
            raise ValueError(f"State '{state_override}' not found in states_queue.json")

        start = int(self.data.get("current_index", 0)) % len(states)
        return [((start + i) % len(states), states[(start + i) % len(states)]) for i in range(len(states))]

    def mark_state_processed(
        self,
        state_idx: int,
        leads_added: int,
        last_basketball_page: Optional[int] = None,
        advance_cursor: bool = True,
    ) -> None:
        states = self.data["states"]
        st = states[state_idx]
        st["last_scraped"] = datetime.now().isoformat(timespec="seconds")
        st["times_scraped"] = int(st.get("times_scraped", 0)) + 1
        st["total_leads_found"] = int(st.get("total_leads_found", 0)) + leads_added
        if last_basketball_page is not None:
            st["last_basketball_page"] = last_basketball_page
        if advance_cursor:
            self.data["current_index"] = (state_idx + 1) % len(states)
        self.data["last_run_date"] = date.today().isoformat()
        self.save()


def _load_seen_domains() -> set[str]:
    if not config.SEEN_DOMAINS_PATH.exists():
        return set()
    try:
        with config.SEEN_DOMAINS_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
            return set(data.get("domains", []))
    except Exception:
        return set()


def _save_seen_domains(domains: set[str]) -> None:
    tmp = config.SEEN_DOMAINS_PATH.with_suffix(".json.tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump({"updated_at": datetime.now().isoformat(timespec="seconds"), "domains": sorted(domains)}, f, indent=2)
    tmp.replace(config.SEEN_DOMAINS_PATH)


def _interleave(list_a: list[ClubCandidate], list_b: list[ClubCandidate]) -> list[ClubCandidate]:
    """Interleave Volleyball and Basketball candidates 1:1 for balanced daily batches."""
    out: list[ClubCandidate] = []
    for i in range(max(len(list_a), len(list_b))):
        if i < len(list_a):
            out.append(list_a[i])
        if i < len(list_b):
            out.append(list_b[i])
    return out


class LeadScraper:
    """Coordinates state-by-state discovery, verification, and net-new lead collection."""

    def __init__(self, enable_playwright: bool = config.ENABLE_PLAYWRIGHT):
        self.client = HttpClient(enable_playwright=enable_playwright)
        self.queue = StateQueueManager()

    def close(self) -> None:
        self.client.close()

    def collect_leads(
        self,
        target_count: int = config.DAILY_LEAD_TARGET,
        existing_emails: Optional[set[str]] = None,
        state_override: Optional[str] = None,
        sport_filter: str = "both",
        ignore_domain_cache: bool = False,
        update_queue: bool = True,
        on_batch_ready=None,
    ) -> list[LeadRecord]:
        known_emails = {e.strip().lower() for e in (existing_emails or set()) if e}
        seen_domains = set() if ignore_domain_cache else _load_seen_domains()
        collected: list[LeadRecord] = []

        ordered_states = self.queue.get_ordered_states(state_override=state_override)
        logger.info(
            "Starting lead scrape: target=%d net-new leads, sport=%s, existing_emails=%d",
            target_count,
            sport_filter,
            len(known_emails),
        )

        for state_idx, state_entry in ordered_states:
            if len(collected) >= target_count:
                break

            state_code = state_entry["code"]
            logger.info("=== Processing state: %s (%s) ===", state_entry["name"], state_code)

            vb_candidates: list[ClubCandidate] = []
            bb_candidates: list[ClubCandidate] = []
            last_bb_page = state_entry.get("last_basketball_page", 0)

            remaining = target_count - len(collected)
            per_sport_cap = min(90, max(18, remaining * 3))
            bb_pages = 2 if remaining <= 15 else 5

            if sport_filter in ("both", "volleyball"):
                vb_candidates = discover_usav_volleyball_clubs(
                    self.client, state_entry, max_candidates=per_sport_cap
                )

            if sport_filter in ("both", "basketball"):
                bb_candidates, last_bb_page = discover_basketball_clubs(
                    self.client,
                    state_entry,
                    max_candidates=per_sport_cap,
                    max_pages=bb_pages,
                )

            combined = _interleave(vb_candidates, bb_candidates)
            filtered_candidates: list[ClubCandidate] = []
            for cand in combined:
                domain = extract_domain(cand.website_url)
                if domain and domain in seen_domains:
                    continue
                if domain:
                    seen_domains.add(domain)
                filtered_candidates.append(cand)

            state_leads: list[LeadRecord] = []

            def _verify_worker(cand: ClubCandidate) -> Optional[LeadRecord]:
                worker_client = HttpClient(enable_playwright=False)
                try:
                    return crawl_and_verify_club(worker_client, cand)
                finally:
                    worker_client.close()

            wave_size = 20
            for wave_start in range(0, len(filtered_candidates), wave_size):
                if len(collected) >= target_count:
                    break
                wave = filtered_candidates[wave_start : wave_start + wave_size]
                with ThreadPoolExecutor(max_workers=10) as pool:
                    futures = [pool.submit(_verify_worker, c) for c in wave]
                    for fut in as_completed(futures):
                        if len(collected) >= target_count:
                            break
                        try:
                            lead = fut.result()
                        except Exception as exc:
                            logger.debug("Worker error: %s", exc)
                            continue
                        if lead is None:
                            continue

                        email_norm = lead.direct_email.strip().lower()
                        if email_norm in known_emails:
                            logger.info("Skipping duplicate email already in pipeline: %s", email_norm)
                            continue

                        known_emails.add(email_norm)
                        collected.append(lead)
                        state_leads.append(lead)
                        logger.info(
                            "[%d/%d] VERIFIED LEAD: %s | %s | %s | %s %s (%s) | %s",
                            len(collected),
                            target_count,
                            lead.club_name,
                            lead.sport,
                            lead.city_state,
                            lead.coach_first_name,
                            lead.coach_last_name,
                            lead.title_role,
                            lead.direct_email,
                        )

            if state_leads and on_batch_ready is not None:
                on_batch_ready(state_leads)

            if update_queue:
                self.queue.mark_state_processed(
                    state_idx=state_idx,
                    leads_added=len(state_leads),
                    last_basketball_page=last_bb_page,
                    advance_cursor=(state_override is None),
                )
            if not ignore_domain_cache:
                _save_seen_domains(seen_domains)

        if update_queue:
            self.queue.data["total_runs"] = int(self.queue.data.get("total_runs", 0)) + 1
            self.queue.save()

        logger.info("Scrape complete: %d net-new verified leads collected.", len(collected))
        return collected
