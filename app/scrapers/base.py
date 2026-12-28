"""Shared scraper plumbing: polite HTTP, retries with backoff, robots.txt,
and the normalisation helpers every source needs.

HTML is only ever read where the site publishes structured data for it:
WordPress REST JSON, schema.org JSON-LD blocks, or an email you already own
(Gmail). No fragile CSS-selector scraping anywhere.
"""
from __future__ import annotations

import logging
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from app.config import Config

log = logging.getLogger("jobbot.scraper")

MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10,
    "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"(?:\+?265[\s\-.]?\d{3}[\s\-.]?\d{3}|\b0\d{8}\b)")
URL_RE = re.compile(r"https?://[^\s\"')<>,]+", re.IGNORECASE)


@dataclass
class RawListing:
    source_key: str
    external_id: str
    url: str
    title: str
    employer: str
    location: str
    description: str
    posted_at: datetime | None = None
    deadline: datetime | None = None
    deadline_text: str | None = None
    apply_method: str = "unknown"      # email | whatsapp | web_form | portal | post | unknown
    apply_target: str | None = None
    instructions: str | None = None
    scam_flags: list[str] = field(default_factory=list)
    raw_meta: dict[str, Any] = field(default_factory=dict)


class ScraperError(RuntimeError):
    """Raised when a source cannot be read. Always surfaces as an alert."""


class SourceBlocked(ScraperError):
    """The site refuses automated access (robots.txt, bot check, HTTP 403) or needs a key we do not have.
    Reported quietly once a day instead of on every run, and never worked around."""


class HttpClient:
    """Rate-limited, retried, honest-user-agent HTTP client."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.ua = str(cfg.get("http.user_agent", "Mozilla/5.0 (compatible; NtchitoPilot/1.0)"))
        self.timeout = int(cfg.get("http.timeout_seconds", 25))
        self.delay_ms = 2500
        self._last_request = 0.0
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": self.ua, "Accept-Language": "en-GB,en;q=0.9"})
        self._robots: dict[str, RobotFileParser] = {}

    def _throttle(self) -> None:
        gap = self.delay_ms / 1000.0
        waited = time.monotonic() - self._last_request
        if waited < gap:
            time.sleep(gap - waited + random.uniform(0, 0.4))
        self._last_request = time.monotonic()

    def allowed(self, url: str) -> bool:
        host = urlparse(url).netloc
        if host not in self._robots:
            parser = RobotFileParser()
            parser.set_url(urljoin(url, "/robots.txt"))
            try:
                # Fetch with the same honest User-Agent we use for the job pages.
                # RobotFileParser.read() uses Python-urllib, which many sites 403,
                # producing a false "disallowed" for every URL on the host.
                self._throttle()
                res = self.session.get(parser.url, timeout=min(self.timeout, 15))
                if res.status_code == 200:
                    parser.parse(res.text.splitlines())
                elif res.status_code in (401, 403):
                    parser.disallow_all = True
                else:
                    parser.allow_all = True
            except requests.RequestException as exc:  # network failure -> proceed politely
                log.warning("robots.txt unreadable for %s (%s); proceeding politely", host, exc)
                parser.allow_all = True  # type: ignore[attr-defined]
            self._robots[host] = parser
        try:
            return bool(self._robots[host].can_fetch(self.ua, url))
        except Exception:
            return True

    @retry(
        reraise=True,
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=2, min=2, max=20),
        retry=retry_if_exception_type((requests.RequestException,)),
    )
    def get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        if not self.allowed(url):
            raise SourceBlocked(f"robots.txt disallows {urlparse(url).netloc}{urlparse(url).path} - skipped, as the site asks")
        self._throttle()
        log.info("GET %s", url)
        res = self.session.get(url, params=params, timeout=self.timeout)
        if res.status_code == 429:
            log.warning("429 from %s — backing off", url)
            raise requests.RequestException("HTTP 429 rate limited")
        res.raise_for_status()
        return res.json()

    def fetch(self, url: str) -> str:
        """One polite GET. Raises SourceBlocked when the site says no; never retries or evades a block."""
        if not self.allowed(url):
            raise SourceBlocked(f"robots.txt disallows automated access to {urlparse(url).netloc} - skipped, as the site asks")
        self._throttle()
        try:
            res = self.session.get(url, timeout=self.timeout)
        except requests.RequestException as exc:
            raise ScraperError(f"network error for {urlparse(url).netloc}: {type(exc).__name__}") from None
        head = res.text[:4000].lower()
        if res.status_code in (401, 403, 429) or any(m in head for m in ("bot-check", "just a moment", "captcha", "access denied")) and res.status_code != 200:
            raise SourceBlocked(f"{urlparse(url).netloc} blocks automated requests (HTTP {res.status_code})")
        if "imunify-bot-check" in head and len(res.text) < 6000:
            raise SourceBlocked(f"{urlparse(url).netloc} showed a bot check instead of the page")
        if res.status_code >= 400:
            raise ScraperError(f"HTTP {res.status_code} from {url}")
        return res.text

    @retry(
        reraise=True,
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=2, min=2, max=20),
        retry=retry_if_exception_type((requests.RequestException,)),
    )
    def get_html(self, url: str) -> str:
        if not self.allowed(url):
            raise SourceBlocked(f"robots.txt disallows {urlparse(url).netloc}{urlparse(url).path} - skipped, as the site asks")
        self._throttle()
        res = self.session.get(url, timeout=self.timeout)
        res.raise_for_status()
        return res.text


# --------------------------------------------------------------------------
# Normalisation helpers (shared by every source)
# --------------------------------------------------------------------------

def clean_text(value: str | None) -> str:
    if not value:
        return ""
    text = re.sub(r"<[^>]+>", " ", value)
    text = (
        text.replace("&#8211;", "-").replace("&#8217;", "'").replace("&amp;", "&")
        .replace("&#038;", "&").replace("&nbsp;", " ").replace("&rsquo;", "'")
    )
    return re.sub(r"\s+", " ", text).strip()


# Feeds and job-alert emails sometimes append site/branding tags to the advert
# title, e.g. "Accountant | JOBS IN BLANTYRE | MVUNGI". Those describe where the
# advert was found, not the job, and must never reach an application subject line.
_SOURCE_TAG_RE = re.compile(
    r"\b(?:jobs?\s+(?:in|at|near)\b|vacanc(?:y|ies)\b|careers?\s+in\b|now hiring\b|"
    r"hiring\b|recruit(?:ment|ing)?\b|posted\s+on\b|apply\s+now\b|"
    r"mvungi\b|ntchito\b|jobsearch\s*malawi\b|careersmw\b|careeradmw\b|linkedin\b|telegram\b)",
    re.IGNORECASE,
)
_PURE_LOCATION_RE = re.compile(
    r"^(?:(?:blantyre|lilongwe|mzuzu|zomba)(?:\s*,\s*malawi)?|malawi|anywhere in malawi)$",
    re.IGNORECASE,
)
_BRACKETED_SOURCE_RE = re.compile(
    r"\s*[\[(]\s*[^\[\]()]{0,60}\b(?:jobs?\s+in|mvungi|ntchito|malawi|blantyre|lilongwe|careersmw|linkedin)\b[^\[\]()]{0,40}\s*[\])]\s*$",
    re.IGNORECASE,
)
_DASH_SOURCE_SUFFIX_RE = re.compile(
    r"\s*[-–—|│•·]\s*(?:"
    r"(?:jobs?|vacanc(?:y|ies)|careers?|hiring|recruitment|opportunit(?:y|ies))"
    r"(?:\s+(?:in|at|for|near)\s+[A-Za-z,\s'-]+)?"
    r"|\b(?:mvungi|ntchito|jobsearch\s*malawi|careersmw|careeradmw|linkedin)\b"
    r")\s*$",
    re.IGNORECASE,
)


def clean_job_title(title: str | None) -> str:
    """Return the advert title without scraped-from / site-branding suffixes."""
    text = clean_text(title)
    if not text:
        return ""
    # Normalise stray ellipses / replacement characters from scraped titles.
    text = clean_text(re.sub(r"\s*[\ufffd…]+\s*", " ", text))
    text = re.sub(r"^\s*[-–—|│•·]+\s*", "", text)
    if "|" in text or "│" in text:
        parts = re.split(r"\s*[|│]\s*", text)
        while len(parts) > 1:
            tail = parts[-1].strip()
            is_source_tag = bool(
                _SOURCE_TAG_RE.search(tail)
                or _PURE_LOCATION_RE.fullmatch(tail)
                or (len(tail.split()) == 1 and 2 <= len(tail) <= 24 and (tail.isupper() or _SOURCE_TAG_RE.search(tail)))
            )
            if not is_source_tag:
                break
            parts.pop()
        text = " | ".join(p.strip() for p in parts if p.strip())
    for _ in range(4):
        before = text
        text = _BRACKETED_SOURCE_RE.sub("", text)
        text = _DASH_SOURCE_SUFFIX_RE.sub("", text)
        if text == before:
            break
    return clean_text(text.rstrip(" |-–—•·"))


def parse_deadline(text: str, posted_at: datetime | None) -> tuple[datetime | None, str | None]:
    """Best-effort deadline extraction. Returns (datetime, matched_phrase).

    Honest limitation: WP Job Manager's _job_expires meta is NOT exposed by the
    public REST API on either board, so the deadline usually has to come from the
    description text. When nothing is found we return None and the caller applies
    matching.default_deadline_days.
    """
    text = re.sub(r"(?<=\d)(?:st|nd|rd|th)\b", "", text or "", flags=re.IGNORECASE)
    m = re.search(
        r"(?:closing date|closes|apply (?:by|not later than)|applications? (?:close|closing)|deadline|on or before|not later than)"
        r"[^0-9]{0,25}(\d{1,2})\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})",
        text,
        re.IGNORECASE,
    )
    if m:
        month = MONTHS.get(m.group(2)[:3].lower())
        if month:
            try:
                dt = datetime(int(m.group(3)), month, int(m.group(1)), 23, 59, tzinfo=timezone.utc)
                return dt, m.group(0)
            except ValueError:
                pass
    m2 = re.search(r"(?:closing date|apply by|deadline)[^0-9]{0,15}(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})", text, re.IGNORECASE)
    if m2:
        day, month, year = (int(g) for g in m2.groups())
        if year < 100:
            year += 2000
        try:
            return datetime(year, month, day, 23, 59, tzinfo=timezone.utc), m2.group(0)
        except ValueError:
            pass
    m3 = re.search(r"within\s+(\d{1,3})\s+(day|week)s?", text, re.IGNORECASE)
    if m3:
        base = posted_at or datetime.now(timezone.utc)
        delta = int(m3.group(1)) * (7 if m3.group(2).lower() == "week" else 1)
        return base + timedelta(days=delta), m3.group(0)
    return None, None


def detect_apply_method(text: str, application_field: str = "") -> tuple[str, str | None, str | None]:
    """Return (method, target, instructions).

    WP Job Manager stores whatever the poster typed in _application: sometimes an
    email, sometimes a URL. WhatsApp and postal instructions only ever appear in
    the body text, so the body is searched too.
    """
    app = (application_field or "").strip()
    lower = text.lower()
    instructions: str | None = None

    how = re.search(r"(?:how to apply|to apply|application(?:s)? (?:should|must)|interested candidates)[^.]{0,220}", text, re.IGNORECASE)
    if how:
        instructions = clean_text(how.group(0))

    if "whatsapp" in lower:
        phone = PHONE_RE.search(text)
        if phone:
            raw = re.sub(r"[^\d]", "", phone.group(0))
            if raw.startswith("0") and len(raw) == 9:
                raw = "265" + raw[1:]
            return "whatsapp", f"+{raw}" if not raw.startswith("+") else raw, instructions
        return "whatsapp", None, instructions

    if EMAIL_RE.fullmatch(app):
        return "email", app, instructions
    if app.startswith("http"):
        kind = "portal" if re.search(r"portal|careers|recruit|apply", app, re.IGNORECASE) else "web_form"
        return kind, app, instructions

    email = EMAIL_RE.search(text)
    if re.search(r"(send|email|submit)[^.]{0,60}(cv|application|curriculum)", lower) and email:
        return "email", email.group(0), instructions
    if re.search(r"apply (online|through|via)|online application|careers (page|portal)|e-recruitment", lower):
        url = URL_RE.search(text)
        return "portal", url.group(0) if url else None, instructions
    if re.search(r"hand[- ]deliver|courier|postal address|p\.?\s?o\.?\s?box|private bag", lower):
        return "post", None, instructions
    if email:
        return "email", email.group(0), instructions
    if URL_RE.search(text):
        return "web_form", URL_RE.search(text).group(0), instructions
    return "unknown", None, instructions


def detect_scam(cfg: Config, title: str, description: str, employer: str, target: str | None) -> list[str]:
    """Flag concrete warning signs, not ordinary recruitment details."""
    flags: list[str] = []
    hay = f"{title} {description}".lower()

    # Check configured scam patterns.
    for pattern in cfg.get("safety.scam_patterns", []) or []:
        try:
            if re.search(str(pattern), hay, re.IGNORECASE):
                flags.append(f"Potential fraud indicator: {pattern}")
        except re.error:
            if str(pattern).lower() in hay:
                flags.append(f"Potential fraud indicator: {pattern}")

    # Flag an unusually high pay promise combined with no experience required.
    if re.search(
        r"(no experience|anyone can apply).{0,80}(usd|mwk)\s?\d{3,}",
        hay,
        re.IGNORECASE
    ):
        flags.append("Unrealistic pay promise with no requirements")

    return list(dict.fromkeys(flags))


class Scraper:
    """Base class. Subclasses implement fetch()."""

    key = "base"
    name = "Base"

    def __init__(self, cfg: Config, http: HttpClient | None = None):
        self.cfg = cfg
        self.http = http or HttpClient(cfg)
        self.source_cfg: dict[str, Any] = cfg.get(f"sources.{self.key}", {}) or {}
        self.http.delay_ms = int(self.source_cfg.get("request_delay_ms", 2500))

    @property
    def enabled(self) -> bool:
        return bool(self.source_cfg.get("enabled", False))

    def fetch(self) -> list[RawListing]:  # pragma: no cover - interface
        raise NotImplementedError

    def run(self) -> list[RawListing]:
        if not self.enabled:
            log.info("source %s disabled in config.yaml — skipping", self.key)
            return []
        try:
            rows = self.fetch()
        except ScraperError as exc:
            raise
        except Exception as exc:
            raise ScraperError(f"{self.key}: {type(exc).__name__}: {exc}") from exc
        for row in rows:
            row.title = clean_job_title(row.title) or row.title
            row.description = row.description or row.title
            if row.deadline is None:
                row.deadline, row.deadline_text = parse_deadline(row.description, row.posted_at)
            default_days = int(self.cfg.get("matching.default_deadline_days", 14))
            if row.deadline is None:
                base = row.posted_at or datetime.now(timezone.utc)
                row.deadline = base + timedelta(days=default_days)
                row.deadline_text = f"no deadline published; assumed {default_days} days after posting"
            method, target, instructions = detect_apply_method(row.description, row.apply_target or "")
            if row.apply_method == "unknown":
                row.apply_method, row.apply_target = method, target
            elif target and not row.apply_target:
                row.apply_target = target
            row.instructions = row.instructions or instructions
            row.scam_flags = detect_scam(self.cfg, row.title, row.description, row.employer, row.apply_target)
        return rows
