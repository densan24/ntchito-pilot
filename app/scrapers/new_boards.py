"""More Malawi job sources: Mvungi, Online Job Vacancies MW, Profdir, AllJobspo, ReliefWeb (+ UNjobs, off by policy).

How each one is read, and what was and was not verified (checked live 2026-11-26 from the build environment):

  mvungi.com        VERIFIED  listing pages /jobs_list.php?page=N link to /job_detail.php?id=N; detail pages carry the
                              full advert text, a "Closes" date and usually a mailto: apply address. It also lists jobs in
                              Zambia/South Africa, so rows are kept only when the place is Malawian.
  onlinejobmw.com   PARTLY    listing /job-vacancies/ links to /vacancies/<slug>/; detail pages give Type, Posted on,
                              Location, Expiry Date and Company, but the advert itself is usually a poster IMAGE, so the
                              description is thin and there is normally no email -> routed to "manual action". The site
                              also runs a bot check; if it shows one, the source is skipped quietly.
  mw.profdir.com    UNVERIFIED  the site refused the build environment (bot detection). Generic reader below; it works
  jobsinmalawi.alljobspo.com   only if the site serves your normal home connection. If it blocks, it is skipped quietly.
  reliefweb.int     OFFICIAL API. Needs a free, pre-approved "appname" (https://apidoc.reliefweb.int). Put it in .env as
                    RELIEFWEB_APPNAME=... Without it the source is skipped quietly. The website itself blocks bots.
  unjobs.org        its robots.txt forbids automated access, so it is NOT scraped (see config.yaml note).

Nothing here tries to get around a block: robots.txt is obeyed, there is no login, and one block = skip + one quiet note a day.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from app.scrapers.base import MONTHS, RawListing, Scraper, ScraperError, SourceBlocked, clean_text
from app.scrapers.malawi_boards import extract_json_ld

log = logging.getLogger("jobbot.scraper.more")

MALAWI_PLACES = {
    "malawi", "lilongwe", "blantyre", "mzuzu", "zomba", "kasungu", "mangochi", "salima", "dedza", "dowa", "ntcheu",
    "ntchisi", "nkhotakota", "nkhata bay", "karonga", "chitipa", "rumphi", "mzimba", "likoma", "balaka", "machinga",
    "mulanje", "phalombe", "thyolo", "chikwawa", "nsanje", "chiradzulu", "mwanza", "neno", "mchinji", "dwangwa",
    "ekwendeni", "chilomoni", "mpemba", "nkhamenya", "limbe", "remote", "nationwide", "all districts", "countrywide",
}
OTHER_COUNTRIES = ("zambia", "south africa", "zimbabwe", "botswana", "namibia", "mozambique", "tanzania", "kenya", "uganda")


def known_urls(cfg) -> set[str]:
    """URLs already stored, so detail pages are not downloaded again every few hours."""
    try:
        con = sqlite3.connect(str(cfg.db_path))
        rows = con.execute("SELECT url FROM listings").fetchall()
        con.close()
        return {r[0] for r in rows if r[0]}
    except Exception:
        return set()


def is_malawian(*texts: str) -> bool:
    hay = " ".join(t for t in texts if t).lower()
    if any(c in hay for c in OTHER_COUNTRIES) and "malawi" not in hay:
        return False
    return any(re.search(rf"(?<![a-z]){re.escape(p)}(?![a-z])", hay) for p in MALAWI_PLACES)


def page_links(html: str, base: str, link_regex: str) -> list[str]:
    pat, seen, out = re.compile(link_regex), set(), []
    for a in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        url = urljoin(base, a["href"]).split("#")[0]
        if pat.search(url) and url not in seen:
            seen.add(url)
            out.append(url)
    return out


def parse_date_text(text: str) -> datetime | None:
    m = re.search(r"(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})", text or "")
    if m and m.group(2)[:3].lower() in MONTHS:
        try:
            return datetime(int(m.group(3)), MONTHS[m.group(2)[:3].lower()], int(m.group(1)), 23, 59, tzinfo=timezone.utc)
        except ValueError:
            pass
    m = re.search(r"([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})", text or "")
    if m and m.group(1)[:3].lower() in MONTHS:
        try:
            return datetime(int(m.group(3)), MONTHS[m.group(1)[:3].lower()], int(m.group(2)), 23, 59, tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def mailto(soup: BeautifulSoup, own_domain: str) -> str | None:
    for a in soup.find_all("a", href=True):
        if a["href"].lower().startswith("mailto:"):
            addr = a["href"][7:].split("?")[0].strip()
            if addr and own_domain not in addr.lower():
                return addr
    return None


def from_json_ld(html: str, url: str, source_key: str) -> RawListing | None:
    for block in extract_json_ld(html):
        items = block.get("@graph", [block]) if isinstance(block, dict) else []
        for it in items:
            if isinstance(it, dict) and str(it.get("@type", "")).lower() == "jobposting":
                org = it.get("hiringOrganization") or {}
                loc = it.get("jobLocation") or {}
                loc = loc[0] if isinstance(loc, list) and loc else loc
                addr = (loc or {}).get("address", {}) if isinstance(loc, dict) else {}
                place = ", ".join(str(addr.get(k)) for k in ("addressLocality", "addressRegion", "addressCountry") if isinstance(addr, dict) and addr.get(k)) or "Malawi"
                posted = valid = None
                for attr, name in (("datePosted", "posted"), ("validThrough", "valid")):
                    try:
                        v = datetime.fromisoformat(str(it.get(attr, "")).replace("Z", "+00:00")) if it.get(attr) else None
                    except ValueError:
                        v = None
                    if v is not None and v.tzinfo is None:
                        v = v.replace(tzinfo=timezone.utc)
                    posted, valid = (v, valid) if name == "posted" else (posted, v)
                return RawListing(source_key, url, url, clean_text(it.get("title")), clean_text(org.get("name") if isinstance(org, dict) else str(org)) or "Unknown employer",
                                  place, clean_text(it.get("description")), posted_at=posted, deadline=valid,
                                  deadline_text="from the site's structured data" if valid else None)
    return None


def text_lines(soup: BeautifulSoup) -> list[str]:
    for t in soup(["script", "style", "noscript", "nav", "footer", "header"]):
        t.decompose()
    return [l.strip() for l in soup.get_text("\n").split("\n") if l.strip()]


def value_after(lines: list[str], label: str) -> str:
    for i, l in enumerate(lines):
        if l.lower().rstrip(":").strip() == label.lower() and i + 1 < len(lines):
            return lines[i + 1]
        m = re.match(rf"^{re.escape(label)}\s*[:\-]\s*(.+)$", l, re.IGNORECASE)
        if m:
            return m.group(1)
    return ""


class DetailBoard(Scraper):
    """Shared flow: read listing page(s) -> new job links -> read each new detail page -> RawListing."""

    key = "detail_board"
    name = "HTML job board"
    default_link_regex = r"/(?:job|jobs|vacanc\w*)/[^/?#]+/?$"

    def list_urls(self) -> list[str]:
        urls = [str(u) for u in (self.source_cfg.get("list_urls") or [])]
        pages = int(self.source_cfg.get("max_pages", 1))
        out: list[str] = []
        for u in urls:
            if "{page}" in u:
                out += [u.format(page=n) for n in range(1, pages + 1)]
            else:
                out.append(u)
        return out

    def fetch(self) -> list[RawListing]:
        regex = str(self.source_cfg.get("link_regex") or self.default_link_regex)
        cap = int(self.source_cfg.get("detail_cap", 12))
        known = known_urls(self.cfg)
        links: list[str] = []
        for url in self.list_urls():
            try:
                html = self.http.fetch(url)
            except SourceBlocked:
                if links:
                    break
                raise
            for l in page_links(html, url, regex):
                if l not in links:
                    links.append(l)
        fresh = [l for l in links if l not in known][:cap]
        log.info("%s: %d links, %d new", self.key, len(links), len(fresh))
        out: list[RawListing] = []
        for link in fresh:
            try:
                row = self.parse_detail(self.http.fetch(link), link)
            except SourceBlocked:
                break
            except ScraperError as exc:
                log.warning("%s: %s", self.key, exc)
                continue
            if row and self.keep(row):
                out.append(row)
        if links and not out and not fresh:
            log.info("%s: nothing new", self.key)
        return out

    def keep(self, row: RawListing) -> bool:
        return True

    def parse_detail(self, html: str, url: str) -> RawListing | None:
        row = from_json_ld(html, url, self.key)
        soup = BeautifulSoup(html, "html.parser")
        host = urlparse(url).netloc.replace("www.", "")
        email = mailto(soup, host)
        if row is None:
            og = soup.find("meta", property="og:title")
            h1 = soup.find("h1")
            title = clean_text((h1.get_text(" ") if h1 else "") or (og["content"] if og and og.get("content") else "") or (soup.title.string if soup.title else ""))
            title = re.split(r"\s+[|–—-]\s+", title)[0].strip()
            lines = text_lines(soup)
            body = " ".join(lines)[:8000]
            if not title:
                return None
            row = RawListing(self.key, url, url, title, value_after(lines, "Company") or "Unknown employer",
                             value_after(lines, "Location") or "Malawi", body)
        if email:
            row.apply_method, row.apply_target = "email", email
        return row


class MvungiScraper(DetailBoard):
    key = "mvungi"
    name = "Mvungi Job Master (mvungi.com)"
    default_link_regex = r"mvungi\.com/job_detail\.php\?id=\d+"

    def parse_detail(self, html: str, url: str) -> RawListing | None:
        soup = BeautifulSoup(html, "html.parser")
        email = mailto(soup, "mvungi.com")
        ttl = soup.title.string if soup.title and soup.title.string else ""
        og = soup.find("meta", property="og:title")
        title = clean_text(og["content"] if og and og.get("content") else ttl.split(" — ")[0])
        lines = text_lines(soup)
        employer = value_after(lines, "Company")
        if not employer and " — " in ttl:
            employer = ttl.split(" — ", 1)[1].split(" | ")[0]
        location = value_after(lines, "Location")
        if not location:
            m = re.search(r"Jobs in ([^|]+)\|", ttl)
            location = m.group(1).strip() if m else ""
        try:
            a = lines.index("Job description") + 1
            b = next(i for i in range(a, len(lines)) if lines[i] in ("At a glance", "More open roles"))
            description = "\n".join(lines[a:b])
        except (ValueError, StopIteration):
            description = " ".join(lines)[:6000]
        closes = value_after(lines, "Closes")
        deadline = parse_date_text(closes) or parse_date_text(description)
        m = re.search(r"/job_detail\.php\?id=(\d+)", url) or re.search(r"id=(\d+)", url)
        if not title:
            return None
        row = RawListing(self.key, m.group(1) if m else url, url, title, clean_text(employer) or "Unknown employer",
                         clean_text(location) or "Malawi", description, posted_at=None, deadline=deadline,
                         deadline_text=f"Closes {closes}" if deadline and closes else None)
        if email:
            row.apply_method, row.apply_target = "email", email
        row.raw_meta["place_ok"] = is_malawian(location, employer, description[:600])
        return row

    def keep(self, row: RawListing) -> bool:
        return bool(row.raw_meta.get("place_ok", True))


class OnlineJobMwScraper(DetailBoard):
    key = "onlinejobmw"
    name = "Online Job Vacancies in Malawi (onlinejobmw.com)"
    default_link_regex = r"onlinejobmw\.com/vacancies/[^/?#]+/?$"

    def parse_detail(self, html: str, url: str) -> RawListing | None:
        soup = BeautifulSoup(html, "html.parser")
        h1 = soup.find("h1")
        og = soup.find("meta", property="og:title")
        title = clean_text(h1.get_text(" ") if h1 else (og["content"].split(" | ")[0] if og and og.get("content") else ""))
        lines = text_lines(soup)
        company = value_after(lines, "Company")
        if not company:
            for l in lines:
                m = re.match(r"^Company:\s*(.+)$", l, re.IGNORECASE)
                if m:
                    company = m.group(1)
                    break
        loc = value_after(lines, "Location") or "Malawi"
        expiry = value_after(lines, "Expiry Date")
        posted = value_after(lines, "Posted on")
        jtype = value_after(lines, "Type")
        if not title:
            return None
        body = " ".join(lines)
        description = f"{title}. Employer: {company or 'not stated'}. Location: {loc}. Type: {jtype}. " \
                      f"The full advert is a poster image on the website; open the listing to read it. {body[:1500]}"
        return RawListing(self.key, url, url, title, clean_text(company) or "Unknown employer", clean_text(loc), description,
                          posted_at=parse_date_text(posted), deadline=parse_date_text(expiry),
                          deadline_text=f"Expiry Date {expiry}" if expiry else None)


class ProfdirScraper(DetailBoard):
    key = "profdir"
    name = "Profdir Malawi (mw.profdir.com)"
    default_link_regex = r"profdir\.com/(?:jobs?|job-details?|vacanc\w*)/[^/?#]+"


class AllJobspoScraper(DetailBoard):
    key = "alljobspo"
    name = "AllJobspo Malawi (jobsinmalawi.alljobspo.com)"
    default_link_regex = r"alljobspo\.com/(?:job|jobs|vacanc\w*)/[^/?#]+"


class ReliefWebScraper(Scraper):
    """Official ReliefWeb API (v2). Needs RELIEFWEB_APPNAME in .env (free, approved by ReliefWeb)."""

    key = "reliefweb"
    name = "ReliefWeb (Malawi jobs)"

    def fetch(self) -> list[RawListing]:
        appname = os.getenv("RELIEFWEB_APPNAME", "").strip()
        if not appname:
            raise SourceBlocked("ReliefWeb needs a free approved appname: request one at apidoc.reliefweb.int, then add RELIEFWEB_APPNAME=... to .env")
        body = {
            "limit": int(self.source_cfg.get("per_page", 40)),
            "sort": ["date.created:desc"],
            "filter": {"field": "country.iso3", "value": "MWI"},
            "fields": {"include": ["title", "body", "how_to_apply", "date.created", "date.closing", "source.name",
                                   "country.name", "city.name", "url", "type.name"]},
        }
        self.http._throttle()
        try:
            res = self.http.session.post("https://api.reliefweb.int/v2/jobs", params={"appname": appname}, json=body, timeout=self.http.timeout)
        except Exception as exc:
            raise ScraperError(f"reliefweb: network error ({type(exc).__name__})") from None
        if res.status_code in (401, 403):
            raise SourceBlocked("ReliefWeb refused the appname (not approved yet?). Request or check it at apidoc.reliefweb.int")
        if not res.ok:
            raise ScraperError(f"reliefweb: HTTP {res.status_code}")
        out: list[RawListing] = []
        for item in res.json().get("data", []):
            f = item.get("fields", {})
            def dt(key: str) -> datetime | None:
                try:
                    return datetime.fromisoformat(str((f.get("date") or {}).get(key, "")).replace("Z", "+00:00")) if (f.get("date") or {}).get(key) else None
                except ValueError:
                    return None
            sources = f.get("source") or []
            cities = ", ".join(c.get("name", "") for c in f.get("city") or [] if c.get("name"))
            text = clean_text(f.get("body", "")) + " HOW TO APPLY: " + clean_text(f.get("how_to_apply", ""))
            out.append(RawListing(self.key, str(item.get("id")), f.get("url") or f"https://reliefweb.int/job/{item.get('id')}",
                                  clean_text(f.get("title")), (sources[0].get("name") if sources else "") or "Unknown employer",
                                  cities or "Malawi", text, posted_at=dt("created"), deadline=dt("closing"),
                                  deadline_text="closing date from ReliefWeb" if dt("closing") else None))
        return out


class UnjobsScraper(Scraper):
    """Deliberately not scraped: unjobs.org's robots.txt forbids automated access. Kept only so config.yaml can say why."""

    key = "unjobs"
    name = "UNjobs (not scraped - forbids bots)"

    def fetch(self) -> list[RawListing]:
        raise SourceBlocked("unjobs.org forbids automated access in robots.txt, so it is not scraped. ReliefWeb covers most of the same UN/NGO posts.")
