"""WordPress + WP Job Manager source.

VERIFIED (live, 2026-11-23) for BOTH Malawian boards:

  jobsearchmalawi.com
    robots.txt  -> "User-agent: *  Disallow:"  (everything allowed) + sitemap_index.xml
    stack       -> WordPress (Neve theme) + Yoast SEO + WP Job Manager
    API         -> GET https://jobsearchmalawi.com/wp-json/wp/v2/job-listings
                   ?per_page=25&orderby=date&_fields=id,date,link,title,content,meta
                   HTTP 200, JSON array, no auth required.
    meta keys   -> _job_location, _company_name, _application, _company_website,
                   _filled, _featured, _remote_position, _job_salary

  ntchito.com
    robots.txt  -> blocks only /wp-admin/, WooCommerce paths and ?add-to-cart=
    stack       -> WordPress + WooCommerce + WP Job Manager
    API         -> GET https://ntchito.com/wp-json/wp/v2/job-listings (HTTP 200, JSON)
    caveat      -> meta._company_name is frequently EMPTY. The employer is then
                   taken from the company taxonomy or left as "Unknown employer".

WHAT COULD NOT BE VERIFIED
  * _job_expires (the real WP Job Manager expiry) is NOT present in the public
    REST meta on either site. Deadlines therefore come from the description text
    and fall back to matching.default_deadline_days. Do not trust them blindly.
  * Neither site publishes an RSS feed for job_listing posts (only Yoast XML
    sitemaps), so the REST API is the polite, structured choice.
  * No JavaScript rendering is needed: the REST response already contains the
    full post content. Playwright is NOT used.

Both boards are read at most every `scrape_every_hours` with a >=2.5s gap
between requests, a normal browser User-Agent, and robots.txt checked first.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any

from app.scrapers.base import RawListing, Scraper, ScraperError, clean_text

log = logging.getLogger("jobbot.scraper.wp")

FIELDS = "id,date,link,title,content,excerpt,meta"
COMPANY_HINT = re.compile(
    r"([A-Z][A-Za-z&'.\- ]{3,45}?(?:Limited|Ltd|Plc|Bank|Malawi|Holdings|Trust|SACCO|Authority|Foundation|Institute|Insurance|Microfinance))"
)


class WPJobManagerScraper(Scraper):
    key = "wp_job_manager"
    name = "WordPress Job Manager board"

    def fetch(self) -> list[RawListing]:
        endpoint = str(self.source_cfg.get("endpoint", "")).rstrip("/")
        if not endpoint:
            raise ScraperError(f"{self.key}: no endpoint configured")
        per_page = int(self.source_cfg.get("per_page", 25))
        max_pages = int(self.source_cfg.get("max_pages", 2))

        rows: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            try:
                batch = self.http.get_json(
                    endpoint,
                    params={"per_page": per_page, "page": page, "orderby": "date", "order": "desc", "_fields": FIELDS},
                )
            except ScraperError:
                raise
            except Exception as exc:
                # A 400 with code rest_post_invalid_page_number simply means we ran
                # out of pages; anything else is a real failure worth alerting on.
                message = str(exc)
                if "rest_post_invalid_page_number" in message:
                    break
                raise ScraperError(f"{self.key} page {page}: {message}") from exc
            if not isinstance(batch, list) or not batch:
                break
            rows.extend(batch)
            if len(batch) < per_page:
                break

        if not rows:
            raise ScraperError(f"{self.key}: API responded but returned zero listings (markup may have changed)")

        out: list[RawListing] = []
        for row in rows:
            meta = row.get("meta") or {}
            description = clean_text((row.get("content") or {}).get("rendered") or (row.get("excerpt") or {}).get("rendered"))
            title = clean_text((row.get("title") or {}).get("rendered"))
            employer = str(meta.get("_company_name") or "").strip()
            if not employer:
                found = COMPANY_HINT.search(description)
                employer = found.group(1).strip() if found else "Unknown employer"
            posted = None
            if row.get("date"):
                try:
                    posted = datetime.fromisoformat(str(row["date"]).replace("Z", "+00:00"))
                except ValueError:
                    posted = None
            out.append(
                RawListing(
                    source_key=self.key,
                    external_id=f"{self.key[:3]}-{row.get('id')}",
                    url=str(row.get("link") or ""),
                    title=title or "Untitled",
                    employer=employer,
                    location=str(meta.get("_job_location") or "").strip() or "Malawi",
                    description=description or title,
                    posted_at=posted,
                    apply_method="unknown",
                    apply_target=str(meta.get("_application") or "").strip() or None,
                    raw_meta={"filled": meta.get("_filled"), "remote": meta.get("_remote_position"), "salary": meta.get("_job_salary")},
                )
            )
        log.info("%s: %d listings", self.key, len(out))
        return out


class JobSearchMalawiScraper(WPJobManagerScraper):
    key = "jobsearchmalawi"
    name = "JobSearch Malawi"


class NtchitoScraper(WPJobManagerScraper):
    key = "ntchito"
    name = "ntchito.com"


if __name__ == "__main__":  # stage (a)/(h) self-test: python -m app.scrapers.wp_job_manager
    from app.config import load_config

    cfg = load_config()
    for cls in (JobSearchMalawiScraper, NtchitoScraper):
        scraper = cls(cfg)
        print(f"\n=== {scraper.name} ({scraper.key}) ===")
        if not scraper.enabled:
            print("disabled in config.yaml")
            continue
        try:
            items = scraper.run()
        except ScraperError as exc:
            print("FAILED:", exc)
            continue
        print(f"{len(items)} listings")
        for item in items[:5]:
            print(
                f"  - {item.title} | {item.employer} | {item.location} | "
                f"deadline={item.deadline and item.deadline.date()} ({item.deadline_text}) | "
                f"apply={item.apply_method}:{item.apply_target} | flags={item.scam_flags}"
            )
