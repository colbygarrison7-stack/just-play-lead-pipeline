"""ICP filtering, strict email validation, persona matching, and hook extraction."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from typing import Iterable, Optional
from urllib.parse import urlparse

from bs4 import BeautifulSoup, Tag

import config

EMAIL_REGEX = re.compile(
    r"\b([A-Za-z0-9][A-Za-z0-9._%+-]{0,63}@[A-Za-z0-9.-]{2,253}\.[A-Za-z]{2,12})\b"
)

# Common non-name words that must NEVER be accepted as Coach First or Last Name
NON_NAME_WORDS = {
    "about", "academy", "admin", "administration", "all", "also", "american", "and",
    "apex", "april", "assistant", "association", "athletic", "athletics", "august",
    "ballers", "basketball", "beach", "blaze", "board", "boys", "breakout", "camp",
    "camps", "cascade", "cell", "center", "championship", "championships", "city",
    "click", "clinic", "clinics", "club", "clubs", "coach", "coaches", "coaching",
    "co-founder", "co-owner", "college", "community", "competitive", "contact",
    "corp", "county", "court", "crush", "december", "department", "development",
    "director", "directors", "division", "divisions", "eagles", "east", "elevate",
    "elite", "email", "event", "events", "executive", "facebook", "facility",
    "fall", "family", "faq", "february", "fees", "find", "for", "force", "form",
    "forms", "founder", "founders", "friday", "from", "fundraising", "fury",
    "future", "game", "games", "general", "girls", "grade", "grades", "gym",
    "hawks", "head", "heat", "hello", "help", "here", "high", "home", "hoopers",
    "hoops", "impact", "inc", "indoor", "info", "information", "instagram",
    "january", "join", "july", "june", "junior", "juniors", "knights", "leadership",
    "league", "leagues", "learn", "lions", "llc", "location", "locations", "login",
    "magic", "mail", "main", "manager", "march", "may", "meet", "member", "members",
    "membership", "menu", "middle", "midwest", "mission", "mobile", "monday",
    "more", "national", "news", "next", "north", "northeast", "northwest",
    "november", "october", "office", "official", "open", "operations", "org",
    "organization", "our", "owner", "owners", "pacific", "page", "panthers",
    "parent", "parents", "parks", "payment", "payments", "peak", "phone", "play",
    "player", "players", "policy", "portal", "practice", "premier", "president",
    "privacy", "program", "programs", "questions", "read", "rec", "recreation",
    "recruiting", "region", "regional", "register", "registration", "reign",
    "resources", "roster", "rosters", "rules", "rush", "saturday", "schedule",
    "schedules", "school", "schools", "season", "select", "send", "september",
    "shop", "sign", "site", "south", "southeast", "southwest", "spartans", "sport",
    "sports", "spring", "staff", "stars", "state", "store", "storm", "summer",
    "summit", "sunday", "surge", "team", "teams", "terms", "the", "this", "thunder",
    "thursday", "tigers", "titans", "title", "today", "tournament", "tournaments",
    "training", "travel", "tryout", "tryouts", "tuesday", "tuition", "uniform",
    "uniforms", "united", "usav", "varsity", "view", "vipers", "vision",
    "volleyball", "vbc", "warriors", "wave", "website", "wednesday", "welcome",
    "west", "who", "winter", "with", "wolves", "youth", "your",
    # Common U.S. state words
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho",
    "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana",
    "maine", "maryland", "massachusetts", "michigan", "minnesota",
    "mississippi", "missouri", "montana", "nebraska", "nevada", "hampshire",
    "jersey", "mexico", "york", "carolina", "dakota", "ohio", "oklahoma",
    "oregon", "pennsylvania", "rhode", "island", "tennessee", "texas",
    "utah", "vermont", "virginia", "washington", "wisconsin", "wyoming",
}

BAD_EMAIL_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".bmp",
    ".css", ".js", ".pdf", ".woff", ".woff2", ".ttf", ".mp4", ".mp3",
)

# Strict target persona patterns (priority order)
PERSONA_PATTERNS: list[tuple[int, str, re.Pattern[str]]] = [
    (
        1,
        "Club Founder / Owner",
        re.compile(
            r"\b(?:club\s+)?(?:co-?)?founder\s*(?:&|/|and)\s*(?:club\s+)?(?:co-?)?owner\b",
            re.IGNORECASE,
        ),
    ),
    (
        1,
        "Owner / Head Coach",
        re.compile(
            r"\b(?:club\s+)?(?:co-?)?owner\s*(?:&|/|and)\s*(?:head\s+coach)\b"
            r"|\bhead\s+coach\s*(?:&|/|and)\s*(?:club\s+)?(?:co-?)?owner\b",
            re.IGNORECASE,
        ),
    ),
    (
        1,
        "Founder / Head Coach",
        re.compile(
            r"\b(?:club\s+)?(?:co-?)?founder\s*(?:&|/|and)\s*(?:head\s+coach)\b"
            r"|\bhead\s+coach\s*(?:&|/|and)\s*(?:club\s+)?(?:co-?)?founder\b",
            re.IGNORECASE,
        ),
    ),
    (
        2,
        "Club Founder",
        re.compile(
            r"\b(?:club\s+)?(?:co-?)?founder(?:\s*(?:&|/|and)\s*(?:club\s+)?director)?\b",
            re.IGNORECASE,
        ),
    ),
    (
        2,
        "Owner",
        re.compile(
            r"\b(?:club\s+)?(?:co-?)?owner(?:\s*(?:&|/|and)\s*(?:club\s+)?director)?\b",
            re.IGNORECASE,
        ),
    ),
    (
        3,
        "Head Coach",
        re.compile(
            r"\b(?:(?:boys|girls|youth|travel|varsity|program|club|1[0-8]u|u1[0-8])\s+)?head\s+coach\b"
            r"|\bhead\s+(?:volleyball|basketball)\s+coach\b",
            re.IGNORECASE,
        ),
    ),
]

NAME_TOKEN_RE = r"[A-Z][a-z]{1,18}(?:[-'][A-Z]?[a-z]{1,14})?"
FULL_NAME_RE = re.compile(
    rf"\b(?:Coach\s+)?({NAME_TOKEN_RE})(?:\s+[A-Z]\.?)?\s+({NAME_TOKEN_RE})\b"
)

AGE_DIVISION_RE = re.compile(
    r"\b(?:(8|9|10|11|12|13|14|15|16|17|18)\s*[Uu]\b|[Uu]\s*(8|9|10|11|12|13|14|15|16|17|18)\b|(1[0-8])s\b)"
)

GRADE_DIVISION_RE = re.compile(
    r"\b([3-9]|1[0-2])(?:st|nd|rd|th)\s*(?:[-–to]+\s*([3-9]|1[0-2])(?:st|nd|rd|th))?\s*grade\b",
    re.IGNORECASE,
)

EXPLICIT_TEAM_COUNT_RE = re.compile(
    r"\b(\d{1,3})\+?\s*"
    r"(?:(?:competitive|travel|club|junior|youth|aau|usav|select|boys|girls|regional|national|volleyball|basketball)\s+){0,3}"
    r"teams?\b",
    re.IGNORECASE,
)

TEAM_ROSTER_LABEL_RE = re.compile(
    r"\b(1[0-8]|[89])(?:\s*[Uu]|s)?\s*[-–]?\s*"
    r"(?:black|white|red|blue|gold|silver|navy|green|orange|purple|grey|gray|"
    r"national|regional|select|elite|premier|american|patriot|club|travel|state|"
    r"1|2|3|4|5|a|b)\b",
    re.IGNORECASE,
)


@dataclass
class VerifiedContact:
    first_name: str
    last_name: str
    title_role: str
    email: str
    priority: int = 10
    is_conditional_generic: bool = False


@dataclass
class ClubEvaluation:
    accepted: bool
    rejection_reason: str = ""
    team_count_estimate: Optional[int] = None
    size_note: str = ""
    contact: Optional[VerifiedContact] = None
    personalization_hook: str = ""
    age_divisions: list[str] = field(default_factory=list)


def normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def extract_domain(url: str) -> str:
    try:
        host = urlparse(url).netloc.lower().strip()
        if host.startswith("www."):
            host = host[4:]
        return host.split(":")[0]
    except Exception:
        return ""


def is_valid_person_name(first: str, last: str) -> bool:
    f_clean = first.strip(".,- ")
    l_clean = last.strip(".,- ")
    if not (2 <= len(f_clean) <= 20 and 2 <= len(l_clean) <= 22):
        return False
    if f_clean.lower() in NON_NAME_WORDS or l_clean.lower() in NON_NAME_WORDS:
        return False
    if f_clean.lower() == l_clean.lower():
        return False
    if not re.match(r"^[A-Z][a-zA-Z'-]+$", f_clean):
        return False
    if not re.match(r"^[A-Z][a-zA-Z'-]+$", l_clean):
        return False
    return True


def is_valid_raw_email(email: str) -> bool:
    email = email.strip().lower()
    if not email or len(email) > 120:
        return False
    if not re.match(r"^[a-z0-9][a-z0-9._%+-]{0,63}@[a-z0-9.-]{2,253}\.[a-z]{2,12}$", email):
        return False
    if any(email.endswith(ext) for ext in BAD_EMAIL_EXTENSIONS):
        return False
    local, domain = email.split("@", 1)
    if domain in config.INVALID_EMAIL_DOMAINS:
        return False
    if any(domain.endswith("." + bad) for bad in config.INVALID_EMAIL_DOMAINS):
        return False
    if domain.endswith((".gov", ".k12.tx.us", ".k12.ca.us", ".edu")) or ".k12." in domain:
        return False
    # Strip trailing digits from local part for generic check (e.g. info2@)
    local_base = re.sub(r"\d+$", "", local)
    if local in config.ALWAYS_DISCARD_EMAIL_PREFIXES or local_base in config.ALWAYS_DISCARD_EMAIL_PREFIXES:
        return False
    return True


def is_conditional_generic_email(email: str) -> bool:
    local = email.strip().lower().split("@", 1)[0]
    local_base = re.sub(r"\d+$", "", local)
    return local in config.CONDITIONAL_GENERIC_PREFIXES or local_base in config.CONDITIONAL_GENERIC_PREFIXES


def extract_emails_from_soup(soup: BeautifulSoup) -> list[str]:
    """Extract ONLY explicit emails from mailto: links and visible decoded text."""
    found: list[str] = []
    seen: set[str] = set()

    # 1. mailto: links
    for a in soup.find_all("a", href=True):
        href = html.unescape(a["href"]).strip()
        if href.lower().startswith("mailto:"):
            addr = href[7:].split("?", 1)[0].strip()
            for match in EMAIL_REGEX.findall(addr):
                low = match.lower()
                if low not in seen and is_valid_raw_email(low):
                    seen.add(low)
                    found.append(low)

    # 2. Regex over visible text (excluding script/style tags)
    clone_text = _get_visible_text(soup)
    for match in EMAIL_REGEX.findall(clone_text):
        low = match.lower()
        if low not in seen and is_valid_raw_email(low):
            seen.add(low)
            found.append(low)

    return found


def _get_visible_text(soup: BeautifulSoup) -> str:
    parts: list[str] = []
    for elem in soup.find_all(string=True):
        parent = elem.parent.name if elem.parent else ""
        if parent in {"script", "style", "noscript", "svg", "head"}:
            continue
        txt = str(elem).strip()
        if txt:
            parts.append(txt)
    return " ".join(parts)


def check_directory_level_exclusions(club_name: str, url: str = "") -> Optional[str]:
    """Fast exclusion check BEFORE fetching a club's website."""
    name_low = (club_name or "").lower()
    domain = extract_domain(url)

    if domain:
        if domain.endswith(".gov") or ".k12." in domain or domain.endswith(".edu"):
            return f"Excluded domain ({domain})"

    for sig in config.EXCLUDED_PUBLIC_SCHOOL_SIGNALS:
        if sig in name_low or (domain and sig in domain):
            return f"Excluded public school ({sig.strip()})"

    # High School / Middle School as the actual club name
    if re.search(r"\b(high school|middle school|elementary school|isd|unified school)\b", name_low):
        return "Excluded public school name"

    for sig in config.EXCLUDED_REC_LEAGUE_SIGNALS:
        if sig in name_low or (domain and sig.replace(" ", "") in domain):
            return f"Excluded city/rec/community program ({sig.strip()})"

    return None


def check_site_exclusions(
    club_name: str,
    base_url: str,
    pages_text: dict[str, str],
    titles_text: str,
) -> Optional[str]:
    """Full-site ICP exclusion checks (mega-clubs, public schools, free rec leagues)."""
    quick = check_directory_level_exclusions(club_name, base_url)
    if quick:
        return quick

    identity_blob = f"{club_name} {titles_text}".lower()
    full_text = " ".join(pages_text.values()).lower()

    # 1. Public school identity check
    for sig in config.EXCLUDED_PUBLIC_SCHOOL_SIGNALS:
        if sig in identity_blob:
            return f"Excluded public school site ({sig.strip()})"

    # 2. City rec / free rec league identity check
    for sig in config.EXCLUDED_REC_LEAGUE_SIGNALS:
        if sig in identity_blob:
            return f"Excluded city/rec program ({sig.strip()})"
    if re.search(r"\bfree\s+(?:city\s+)?(?:rec|recreation|recreational)\s+(?:league|program)\b", full_text):
        return "Excluded free city rec league"

    # 3. Mega-club corporate staff title exclusions (strict per ICP)
    for title in config.EXCLUDED_MEGA_CLUB_TITLES:
        pattern = rf"\b{re.escape(title)}\b"
        if re.search(pattern, full_text):
            return f"Excluded mega-club (lists '{title}')"

    return None


def estimate_club_size(
    pages_text: dict[str, str],
    directory_divisions: Optional[list[str]] = None,
) -> tuple[Optional[int], str, bool, list[str]]:
    """
    Estimate team count and validate the 2–15 team ICP window (excluding 30+ mega-clubs).

    Returns:
        (estimated_count, size_note, passes_size_icp, sorted_age_divisions)
    """
    combined = " ".join(pages_text.values())
    combined_low = combined.lower()

    # Collect explicit age divisions (e.g., 12U..18U)
    ages: set[int] = set()
    for m in AGE_DIVISION_RE.finditer(combined):
        val = m.group(1) or m.group(2) or m.group(3)
        if val:
            age = int(val)
            if 8 <= age <= 18:
                ages.add(age)
    if directory_divisions:
        for d in directory_divisions:
            for m in AGE_DIVISION_RE.finditer(d):
                val = m.group(1) or m.group(2) or m.group(3)
                if val:
                    age = int(val)
                    if 8 <= age <= 18:
                        ages.add(age)

    sorted_ages = sorted(ages)
    age_labels = [f"{a}U" for a in sorted_ages]

    # Collect grade divisions if no U-divisions found
    grades: set[int] = set()
    for m in GRADE_DIVISION_RE.finditer(combined):
        g1 = int(m.group(1))
        g2 = int(m.group(2)) if m.group(2) else g1
        for g in range(min(g1, g2), max(g1, g2) + 1):
            if 3 <= g <= 12:
                grades.add(g)

    # Check explicit team counts in club self-description context
    explicit_counts: list[int] = []
    for m in EXPLICIT_TEAM_COUNT_RE.finditer(combined):
        count = int(m.group(1))
        if count <= 0 or count > 250:
            continue
        start = max(0, m.start() - 60)
        end = min(len(combined), m.end() + 60)
        window = combined_low[start:end]
        # Ignore tournament/event counts ("over 100 teams compete in our tournament", "4 teams per pool")
        if any(
            noise in window
            for noise in (
                "tournament", "bracket", "pool", "per court", "per gym",
                "registered for", "competing in", "attended", "nationals",
                "qualifier", "showcase", "classic", "invitational", "championship",
            )
        ):
            continue
        # Prioritize club self-referential phrasing
        if any(
            clue in window
            for clue in (
                "we have", "we field", "we offer", "we sponsor", "we run",
                "our club", "our program", "currently", "features", "consists of",
                "total of", "over ", "more than", "fielding", "grown to",
                "boys and girls", "travel teams", "club teams", "junior teams",
            )
        ):
            explicit_counts.append(count)

    # Count distinct named squad labels (e.g. "14 Black", "15 National", "16-1")
    roster_labels = {
        normalize_whitespace(m.group(0)).lower()
        for m in TEAM_ROSTER_LABEL_RE.finditer(combined)
    }

    # Evaluate mega-club / size boundaries
    max_explicit = max(explicit_counts) if explicit_counts else None
    roster_count = len(roster_labels)

    if max_explicit is not None and max_explicit >= config.MEGA_CLUB_TEAM_THRESHOLD:
        return max_explicit, f"Mega-club ({max_explicit}+ teams listed)", False, age_labels
    if roster_count >= config.MEGA_CLUB_TEAM_THRESHOLD:
        return roster_count, f"Mega-club ({roster_count} distinct team rosters listed)", False, age_labels

    # Enforce 2–15 teams ICP ceiling
    if max_explicit is not None and max_explicit > config.MAX_TEAMS:
        return max_explicit, f"Too large ({max_explicit} teams; ICP is 2–15)", False, age_labels
    if roster_count > config.MAX_TEAMS + 3:
        # Allow tiny regex slack, reject clearly > 18 distinct squad names
        return roster_count, f"Too large ({roster_count} distinct rosters; ICP is 2–15)", False, age_labels

    if max_explicit is not None and max_explicit < config.MIN_TEAMS and roster_count < config.MIN_TEAMS and len(sorted_ages) < 2:
        return max_explicit, f"Single team ({max_explicit} team; ICP is 2–15)", False, age_labels

    # Build a crisp, factual Team Count / Size Note
    div_span = ""
    if len(sorted_ages) >= 2:
        div_span = f"{sorted_ages[0]}U–{sorted_ages[-1]}U"
    elif len(sorted_ages) == 1:
        div_span = f"{sorted_ages[0]}U"
    elif len(grades) >= 2:
        div_span = f"{min(grades)}th–{max(grades)}th grade"

    if max_explicit is not None and config.MIN_TEAMS <= max_explicit <= config.MAX_TEAMS:
        note = f"{max_explicit} teams listed"
        if div_span:
            note += f" ({div_span})"
        return max_explicit, note, True, age_labels

    if config.MIN_TEAMS <= roster_count <= config.MAX_TEAMS:
        note = f"~{roster_count} teams listed"
        if div_span:
            note += f" ({div_span})"
        return roster_count, note, True, age_labels

    if len(sorted_ages) >= 2:
        est = min(config.MAX_TEAMS, max(config.MIN_TEAMS, len(sorted_ages)))
        return est, f"Est. {est}–{min(config.MAX_TEAMS, est * 2)} teams ({div_span} divisions)", True, age_labels

    if len(grades) >= 2:
        est = min(config.MAX_TEAMS, max(config.MIN_TEAMS, len(grades)))
        return est, f"Est. {est} teams ({div_span} divisions)", True, age_labels

    # Multi-age independent youth club without explicit team count printed on site
    if any(k in combined_low for k in ("travel team", "club team", "tryout", "aau", "usav", "junior")):
        return None, "Small/mid independent club (est. 2–15 teams; no mega-club signals)", True, age_labels

    return None, "Insufficient youth club team signals", False, age_labels


def _match_persona_in_text(text: str) -> Optional[tuple[int, str, re.Match[str]]]:
    for priority, label, pattern in PERSONA_PATTERNS:
        m = pattern.search(text)
        if m:
            return priority, label, m
    return None


def _extract_names_near_match(text: str, match: re.Match[str]) -> list[tuple[str, str]]:
    """Find valid human full names right before or right after a role match."""
    results: list[tuple[str, str]] = []
    # Check narrow window around role mention first (80 chars before, 80 chars after)
    start = max(0, match.start() - 90)
    end = min(len(text), match.end() + 90)
    window = text[start:end]

    # Prefer names closest to the role match
    candidates: list[tuple[int, str, str]] = []
    rel_center = match.start() - start
    for nm in FULL_NAME_RE.finditer(window):
        first, last = nm.group(1), nm.group(2)
        if is_valid_person_name(first, last):
            dist = abs(nm.start() - rel_center)
            candidates.append((dist, first, last))

    candidates.sort(key=lambda x: x[0])
    seen: set[tuple[str, str]] = set()
    for _, first, last in candidates:
        key = (first, last)
        if key not in seen:
            seen.add(key)
            results.append(key)
    return results


def _email_matches_name(email: str, first: str, last: str) -> bool:
    local = email.split("@", 1)[0].lower()
    f = first.lower()
    l = last.lower()
    return (
        f in local
        or l in local
        or (len(f) >= 1 and (f[0] + l) in local)
        or (len(l) >= 1 and (f + l[0]) in local)
    )


def _email_conflicts_with_name(email: str, first: str, last: str) -> bool:
    """Return True if the email clearly encodes a different person's first.last name."""
    local = email.split("@", 1)[0].lower()
    m = re.match(r"^([a-z]{3,16})[._-]([a-z]{3,18})\d*$", local)
    if not m:
        return False
    p1, p2 = m.group(1), m.group(2)
    if p1 in NON_NAME_WORDS or p2 in NON_NAME_WORDS:
        return False
    return not _email_matches_name(email, first, last)


def _matches_club_name(first: str, last: str, club_name: str) -> bool:
    if not club_name:
        return False
    full = f"{first} {last}".lower()
    club_low = club_name.lower()
    if full in club_low:
        return True
    club_tokens = set(re.findall(r"[a-z]+", club_low))
    return first.lower() in club_tokens and last.lower() in club_tokens


def extract_verified_contact(
    pages_soups: dict[str, BeautifulSoup],
    club_name: str = "",
) -> Optional[VerifiedContact]:
    """
    Extract a verified Head Coach, Club Founder, or Owner with an explicit on-site email.

    Strict Email Validation Rules:
    - Only explicit emails published on the club's website (mailto: + regex).
    - NEVER guess or synthesize email formats.
    - Discard generic info@ or admin@ emails UNLESS paired directly with the coach's
      full name in the same contact block on the page.
    """
    candidates: list[VerifiedContact] = []
    all_site_emails: set[str] = set()
    named_personas_without_block_email: list[tuple[int, str, str, str]] = []

    # Prioritize staff/contact/about pages before homepage
    ordered_pages = sorted(
        pages_soups.items(),
        key=lambda kv: (
            0
            if any(
                k in kv[0].lower()
                for k in ("staff", "coach", "contact", "director", "about", "leadership")
            )
            else 1
        ),
    )

    for page_url, soup in ordered_pages:
        page_emails = extract_emails_from_soup(soup)
        all_site_emails.update(page_emails)

        # Walk compact semantic blocks (cards, table rows, list items, paragraphs)
        blocks: list[Tag] = []
        for tag in soup.find_all(["tr", "li", "article", "section", "div", "p"]):
            txt = normalize_whitespace(tag.get_text(" ", strip=True))
            if 12 <= len(txt) <= 700:
                blocks.append(tag)

        for block in blocks:
            txt = normalize_whitespace(block.get_text(" ", strip=True))
            persona_hit = _match_persona_in_text(txt)
            if not persona_hit:
                continue

            priority, role_label, role_match = persona_hit
            names = [
                (f, l)
                for (f, l) in _extract_names_near_match(txt, role_match)
                if not _matches_club_name(f, l, club_name)
            ]
            if not names:
                continue

            block_emails = extract_emails_from_soup(block)
            first, last = names[0]

            if block_emails:
                for email in block_emails:
                    cond_generic = is_conditional_generic_email(email)
                    if cond_generic:
                        # Strictly allowed ONLY because it is directly paired with the
                        # coach's full name inside this exact compact contact block!
                        if len(txt) <= 320 and f"{first} {last}".lower() in txt.lower():
                            candidates.append(
                                VerifiedContact(
                                    first_name=first,
                                    last_name=last,
                                    title_role=role_label,
                                    email=email,
                                    priority=priority + 4,  # Prefer direct personal emails first
                                    is_conditional_generic=True,
                                )
                            )
                    else:
                        if _email_conflicts_with_name(email, first, last):
                            continue
                        # Direct personal email in the same contact block
                        name_bonus = -1 if _email_matches_name(email, first, last) else 0
                        candidates.append(
                            VerifiedContact(
                                first_name=first,
                                last_name=last,
                                title_role=role_label,
                                email=email,
                                priority=priority + name_bonus,
                                is_conditional_generic=False,
                            )
                        )
            else:
                named_personas_without_block_email.append((priority, role_label, first, last))

    # Secondary safe match: if a verified Head Coach / Founder / Owner was named on About/Staff,
    # and a NON-generic personal email on the same club site explicitly matches their name
    # (e.g., "Mark Johnson" + "mjohnson@club.com" on /contact), pair them safely!
    # Note: NEVER pair info@/admin@ across different blocks or pages.
    if not any(not c.is_conditional_generic for c in candidates):
        for priority, role_label, first, last in named_personas_without_block_email:
            for email in all_site_emails:
                if is_conditional_generic_email(email):
                    continue
                if _email_matches_name(email, first, last):
                    candidates.append(
                        VerifiedContact(
                            first_name=first,
                            last_name=last,
                            title_role=role_label,
                            email=email,
                            priority=priority + 1,
                            is_conditional_generic=False,
                        )
                    )

    if not candidates:
        return None

    # Pick highest-priority candidate (personal email over conditional generic, Founder/Owner/Head Coach)
    candidates.sort(key=lambda c: (c.is_conditional_generic, c.priority))
    return candidates[0]


def extract_personalization_hook(
    pages_text: dict[str, str],
    age_divisions: list[str],
    sport: str,
) -> str:
    """
    Extract one concrete, grounded personalization detail from homepage/news/tryouts/registration:
    1. Upcoming tryout dates / season
    2. Manual payment or PDF/paper registration notes (Venmo, Zelle, check, mail-in)
    3. Specific tournament / circuit names
    4. Specific age divisions (e.g., 12U–17U)
    """
    # Prioritize tryout/registration/news/home pages
    ordered = sorted(
        pages_text.items(),
        key=lambda kv: (
            0 if any(k in kv[0].lower() for k in ("tryout", "register", "fee", "tuition", "news")) else 1
        ),
    )

    sentences: list[str] = []
    for _, text in ordered:
        for chunk in re.split(r"(?<=[.!?])\s+|\s*\|\s*|\n+", text):
            c = normalize_whitespace(chunk)
            if 25 <= len(c) <= 220:
                sentences.append(c)

    # 1. Upcoming tryouts with specific date / month / season
    tryout_date_re = re.compile(
        r"\btryouts?\b.{0,90}\b("
        r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
        r"aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|"
        r"202[5-8]|spring|summer|fall|winter"
        r")\b",
        re.IGNORECASE,
    )
    for s in sentences:
        if tryout_date_re.search(s):
            return _trim_hook(f"Tryouts noted on site: \"{s}\"")

    # 2. Manual payment / registration notes (Venmo, Zelle, check, cash, PDF form)
    manual_pay_re = re.compile(
        r"\b(venmo|zelle|check(?:s)?\s+payable|mail(?:\s+a)?\s+check|cash\s+or\s+check|"
        r"payment\s+plan|installment|pdf\s+registration|paper\s+form|download.*registration)\b",
        re.IGNORECASE,
    )
    for s in sentences:
        if manual_pay_re.search(s):
            return _trim_hook(f"Registration/payment detail: \"{s}\"")

    # 3. Specific named tournament or circuit
    tourney_re = re.compile(
        r"\b([A-Z][A-Za-z0-9'&-]+(?:\s+[A-Z][A-Za-z0-9'&-]+){1,4}\s+"
        r"(?:National\s+Qualifier|Junior\s+Nationals|Nationals|Championships?|"
        r"Invitational|Classic|Showcase|Circuit|Shootout|Festival|Cup|Series))\b"
    )
    for s in sentences:
        m = tourney_re.search(s)
        if m:
            event_name = m.group(1).strip()
            if len(event_name) >= 8:
                return _trim_hook(f"Competes in {event_name}")

    # 4. Specific age divisions
    if len(age_divisions) >= 2:
        return f"Fields competitive {sport.lower()} teams across {age_divisions[0]}–{age_divisions[-1]} divisions"
    if len(age_divisions) == 1:
        return f"Runs competitive {age_divisions[0]} youth {sport.lower()} program"

    # 5. General tryout or registration mention
    for s in sentences:
        if re.search(r"\b(tryout|evaluation|open\s+gym|registration\s+open)\b", s, re.IGNORECASE):
            return _trim_hook(f"Club update: \"{s}\"")

    return f"Active independent youth {sport.lower()} club listed in regional directory"


def _trim_hook(text: str, max_len: int = 165) -> str:
    text = re.sub(r"[/\\$]{2,}|(?:\$\s*){2,}|\u200b", " ", text)
    text = normalize_whitespace(text)
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip(" ,;:-") + "…"


def evaluate_club(
    club_name: str,
    sport: str,
    base_url: str,
    pages_soups: dict[str, BeautifulSoup],
    directory_divisions: Optional[list[str]] = None,
) -> ClubEvaluation:
    """Run full ICP filtering, team-size estimation, strict email validation, and hook extraction."""
    pages_text = {url: normalize_whitespace(_get_visible_text(soup)) for url, soup in pages_soups.items()}

    titles: list[str] = []
    for soup in pages_soups.values():
        if soup.title and soup.title.string:
            titles.append(soup.title.string.strip())
        h1 = soup.find("h1")
        if h1:
            titles.append(h1.get_text(" ", strip=True))
    titles_text = " ".join(titles)

    # 1. Exclusions
    exclusion = check_site_exclusions(club_name, base_url, pages_text, titles_text)
    if exclusion:
        return ClubEvaluation(accepted=False, rejection_reason=exclusion)

    # 2. Club size (2–15 teams; exclude mega-clubs 30+)
    team_est, size_note, size_ok, age_divs = estimate_club_size(pages_text, directory_divisions)
    if not size_ok:
        return ClubEvaluation(
            accepted=False,
            rejection_reason=size_note,
            team_count_estimate=team_est,
            size_note=size_note,
            age_divisions=age_divs,
        )

    # 3. Strict persona + explicit email validation
    contact = extract_verified_contact(pages_soups, club_name=club_name)
    if not contact:
        return ClubEvaluation(
            accepted=False,
            rejection_reason="No verified Head Coach/Founder/Owner with explicit non-generic email",
            team_count_estimate=team_est,
            size_note=size_note,
            age_divisions=age_divs,
        )

    # 4. Personalization hook
    hook = extract_personalization_hook(pages_text, age_divs, sport)

    return ClubEvaluation(
        accepted=True,
        team_count_estimate=team_est,
        size_note=size_note,
        contact=contact,
        personalization_hook=hook,
        age_divisions=age_divs,
    )
