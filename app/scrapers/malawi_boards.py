"""Careers Malawi (careersmw.com) + CareerAd Malawi (careeradmw.com).

VERIFIED live 2026-11-23 (see docstrings below for exactly what was confirmed
and what could not be). Both respect robots.txt, use a normal browser
User-Agent, and are rate-limited by HttpClient.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from typing import Any

from app.scrapers.base import RawListing, Scraper, ScraperError, clean_text

log = logging.getLogger("jobbot.scraper.boards")

DIGEST_ROW_RE = re.compile(
    r'<tr><td><a href="([^"]+)">([^<]+)</a></td><td>([^<]*)</td><td>([^<]*)</td>'
)
LD_JSON_RE = re.compile(
    r'<script type="application/ld\+json">\s*(\{.*?\})\s*</script>', re.DOTALL
)
CAD_JOB_LINK_RE = re.compile(
    r'href="(https://(?:www\.)?careeradmw\.com/jobs/([a-z0-9\-]+))"'
)


def _parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def extract_json_ld(html: str) -> list[dict[str, Any]]:
    """Parse every JSON-LD block, skipping malformed ones individually.

    careeradmw.com ships one malformed breadcrumb block — it must not kill the
    parse of the ItemList / JobPosting blocks we actually need.
    """
    out: list[dict[str, Any]] = []
    for match in LD_JSON_RE.finditer(html):
        try:
            parsed = json.loads(match.group(1))
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(parsed, dict):
            out.append(parsed)
    return out


class CareersMwScraper(Scraper):
    """Careers Malawi — WordPress with a twist.

    VERIFIED 2026-11-23:
      * robots.txt allows everything except /wp-admin/.
      * Job posts live at the SINGULAR REST route
        GET https://careersmw.com/wp-json/wp/v2/job_listing
        (the plural /job-listings used by the other boards 404s here).
      * Post meta is EMPTY and content is the advert image only — there is no
        machine-readable description, employer or location on the post itself.
      * The daily digest posts ("New Jobs – <date>", regular WP posts) contain
        an HTML table of Job | Employer | Location with links to each job page
        (74 rows on 23 Nov 2026). This scraper merges that table onto the REST
        jobs by job URL.
    NOT VERIFIED / LIMITATIONS:
      * Descriptions stay thin by design (category + employer + location + a
        note to open the listing). Never invent requirements for these rows.
      * If the digest table markup changes, employer/location fall back to
        "Unknown employer" / "Malawi" and the run log says so.
    """

    key = "careersmw"
    name = "Careers Malawi (careersmw.com)"

    def fetch(self) -> list[RawListing]:
        per_page = int(self.source_cfg.get("per_page", 10))
        try:
            jobs: list[dict[str, Any]] = self.http.get_json(
                "https://careersmw.com/wp-json/wp/v2/job_listing",
                params={
                    "per_page": per_page,
                    "orderby": "date",
                    "order": "desc",
                    "_fields": "id,date,link,title,class_list",
                },
            )
        except Exception as exc:
            raise ScraperError(f"{self.key}: job_listing REST failed: {exc}") from exc
        if not jobs:
            raise ScraperError(f"{self.key}: REST returned zero jobs (route may have changed)")

        digest = self._digest_table()
        out: list[RawListing] = []
        for row in jobs:
            link = str(row.get("link") or "")
            enriched = digest.get(link.rstrip("/"), {})
            category = next(
                (
                    c.replace("job_listing_category-", "").replace("-", " ").title()
                    for c in (row.get("class_list") or [])
                    if isinstance(c, str) and c.startswith("job_listing_category-")
                ),
                None,
            )
            employer = enriched.get("employer") or "Unknown employer"
            location = enriched.get("location") or "Malawi"
            parts = [
                f"Category: {category}." if category else None,
                f"Employer: {employer}. Location: {location}.",
                "Full advert is published as an image on careersmw.com — "
                "open the listing to read requirements, deadline and how to apply.",
            ]
            out.append(
                RawListing(
                    source_key=self.key,
                    external_id=f"cmw-{row.get('id')}",
                    url=link,
                    title=clean_text((row.get("title") or {}).get("rendered")) or "Untitled",
                    employer=employer,
                    location=location,
                    description=" ".join(p for p in parts if p),
                    posted_at=_parse_date(row.get("date")),
                )
            )
        log.info("%s: %d jobs (%d enriched from digest)", self.key, len(out), sum(1 for r in out if r.employer != "Unknown employer"))
        return out

    def _digest_table(self) -> dict[str, dict[str, str]]:
        """Latest 'New Jobs' digest posts → {job_url: {employer, location}}."""
        try:
            posts: list[dict[str, Any]] = self.http.get_json(
                "https://careersmw.com/wp-json/wp/v2/posts",
                params={"per_page": 3, "search": "New Jobs", "_fields": "content"},
            )
        except Exception as exc:
            log.warning("%s: digest fetch failed (%s) — continuing without enrichment", self.key, exc)
            return {}
        table: dict[str, dict[str, str]] = {}
        for post in posts:
            html = (post.get("content") or {}).get("rendered") or ""
            for url, _title, employer, location in DIGEST_ROW_RE.findall(html):
                table[url.rstrip("/")] = {
                    "employer": clean_text(employer),
                    "location": clean_text(location),
                }
        if not table:
            log.warning("%s: digest table parsed 0 rows — markup may have changed", self.key)
        return table


class CareerAdMwScraper(Scraper):
    """CareerAd Malawi — custom CodeIgniter app, read via schema.org JSON-LD.

    VERIFIED 2026-11-23:
      * NOT WordPress (no wp-json; 404 with a CodeIgniter stack trace).
      * robots.txt explicitly allows /jobs and blocks /api, /admin, /uploads.
      * GET https://careeradmw.com/jobs carries a JSON-LD ItemList with ~20
        jobs (url + name each).
      * Each detail page carries a JSON-LD JobPosting block: title,
        description, datePosted, hiringOrganization.name, jobLocation, and
        validThrough (a REAL deadline — the only board that publishes one).
      * One breadcrumb JSON-LD block is malformed; the parser skips bad blocks
        individually instead of failing the page.
    POLITENESS: 1 list request + at most `detail_cap` detail pages per run
    (default 6). Jobs beyond the cap are stored title-only. Detail gaps use
    request_delay_ms (default 1000).
    """

    key = "careeradmw"
    name = "CareerAd Malawi (careeradmw.com)"

    def fetch(self) -> list[RawListing]:
        per_page = int(self.source_cfg.get("per_page", 8))
        detail_cap = int(self.source_cfg.get("detail_cap", 6))
        html = self.http.get_html("https://careeradmw.com/jobs")

        items: list[tuple[str, str]] = []
        for block in extract_json_ld(html):
            elements = block.get("itemListElement")
            if block.get("@type") == "ItemList" and isinstance(elements, list):
                for entry in elements:
                    if isinstance(entry, dict) and entry.get("url") and entry.get("name"):
                        items.append((str(entry["url"]), str(entry["name"])))
                if items:
                    break
        if not items:
            seen: set[str] = set()
            for url, slug in CAD_JOB_LINK_RE.findall(html):
                if url in seen or slug == "jobs":
                    continue
                seen.add(url)
                title = re.sub(r"-\d{6,}$", "", slug).replace("-", " ")
                items.append((url, title))
                if len(items) >= per_page:
                    break
        items = items[:per_page]
        if not items:
            raise ScraperError(f"{self.key}: /jobs returned no parseable entries (markup may have changed)")

        out: list[RawListing] = []
        for i, (url, name) in enumerate(items):
            row = RawListing(
                source_key=self.key,
                external_id=f"cad-{url.rstrip('/').rsplit('/', 1)[-1]}",
                url=url,
                title=clean_text(name),
                employer="Unknown employer",
                location="Malawi",
                description="",
                posted_at=None,
            )
            if i < detail_cap:
                self._enrich_from_detail(row)
            if not row.description:
                row.description = (
                    f"{row.title}. Listed on CareerAd Malawi ({url}). "
                    "Open the listing to read requirements, deadline and how to apply."
                )
            out.append(row)
        log.info("%s: %d jobs (%d with full details)", self.key, len(out), min(len(out), detail_cap))
        return out

    def _enrich_from_detail(self, row: RawListing) -> None:
        try:
            html = self.http.get_html(row.url)
        except Exception as exc:
            log.warning("%s: detail fetch failed for %s (%s)", self.key, row.url, exc)
            return
        posting = next(
            (b for b in extract_json_ld(html) if b.get("@type") == "JobPosting"),
            None,
        )
        if not posting:
            return
        if posting.get("title"):
            row.title = clean_text(str(posting["title"]))
        if posting.get("description"):
            row.description = clean_text(str(posting["description"]))
        org = posting.get("hiringOrganization")
        if isinstance(org, dict) and org.get("name"):
            row.employer = clean_text(str(org["name"]))
        loc = posting.get("jobLocation")
        if isinstance(loc, dict):
            addr = loc.get("address") or {}
            if isinstance(addr, dict) and addr.get("addressLocality"):
                row.location = clean_text(str(addr["addressLocality"]))
        posted = _parse_date(posting.get("datePosted"))
        if posted:
            row.posted_at = posted
        valid = _parse_date(posting.get("validThrough"))
        if valid:
            row.deadline = valid
            row.deadline_text = f"validThrough {valid.date().isoformat()} (schema.org)"


if __name__ == "__main__":  # self-test: python -m app.scrapers.malawi_boards
    from app.config import load_config
    from app.scrapers.base import HttpClient

    cfg = load_config()
    http = HttpClient(cfg)
    for cls in (CareersMwScraper, CareerAdMwScraper):
        scraper = cls(cfg, http)
        print(f"\n=== {scraper.name} ({scraper.key}) ===")
        if not scraper.enabled:
            print("disabled in config.yaml")
            continue
        try:
            found = scraper.run()
        except ScraperError as exc:
            print("FAILED:", exc)
            continue
        print(f"{len(found)} listings")
        for item in found[:5]:
            print(
                f"  - {item.title} | {item.employer} | {item.location} | "
                f"deadline={item.deadline} | apply={item.apply_method}:{item.apply_target}"
            )
