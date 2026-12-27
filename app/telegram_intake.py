"""Turn a Telegram advert (past text, link or photo) into an approval-ready draft.

Nothing is emailed from here. The parsed advert goes through the same matcher,
attachment rules and local cover-letter writer as scraped listings, and the usual
Telegram Approve/Reject buttons decide whether an email is actually sent.
"""
from __future__ import annotations

import hashlib
import io
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

from app import database
from app.config import Config
from app.database import Database
from app.documents import whatsapp_message
from app.matcher import Matcher
from app.notifier import Notifier
from app.scrapers.base import (
    EMAIL_RE,
    URL_RE,
    HttpClient,
    clean_job_title,
    clean_text,
    detect_apply_method,
    detect_scam,
    parse_deadline,
)
from app.sender import malawi_now, next_slot
from app.writer import Writer, load_style_samples

log = logging.getLogger("jobbot.intake")

TRIGGER_RE = re.compile(r"^\s*/(?:apply|job|advert)(?:\s+|$)", re.IGNORECASE)
ADVERT_SIGNALS = (
    re.compile(r"\b(?:apply|application|vacancy|vacancies|position|role|job|hiring|recruit)\b", re.I),
    re.compile(r"\b(?:cv|curriculum vitae|cover letter|qualifications|requirements|responsibilities|deadline|closing date)\b", re.I),
    re.compile(r"\b(?:send|email|submit|forward)\s+\w*\s*(?:your\s+)?(?:cv|application)", re.I),
    re.compile(r"@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    URL_RE,
)
BAD_EMAIL_EXT = re.compile(r"\.(?:png|jpe?g|gif|svg|webp|bmp|ico|pdf|docx?)$", re.I)
CORP_STOP = {"inc", "limited", "ltd", "plc", "llc", "the", "of", "and", "co", "company", "corporation", "chai", "mwi", "malawi"}
ORG_SUFFIX = re.compile(
    r"\b(?:ltd|limited|plc|inc|llc|trust|initiative|ministry|department|organisation|organization|"
    r"ngo|company|association|council|bank|foundation|agency|authority|institute|university|college|"
    r"services|group|partners|consultants|mubas|chai)\b",
    re.I,
)
ROLE_WORD = re.compile(
    r"\b(?:intern|internship|officer|assistant|accountant|analyst|manager|coordinator|consultant|"
    r"technician|adviser|advisor|specialist|supervisor|engineer|admin|administrator|treasurer|"
    r"clerk|associate|trainee|graduate|researcher|secretary|receptionist|planner|economist|"
    r"director|head|lead|executive|tender|procurement|finance|monitoring|evaluation)\b",
    re.I,
)
LOCATIONS = re.compile(
    r"\b(?:lilongwe|blantyre|mzuzu|zomba|karonga|salima|mangochi|dedza|kasungu|malawi|remote|"
    r"nancholi|area\s*\d+|capital\s*city)\b",
    re.I,
)

_ocr_engine: Any = None


def clean_email(value: str | None) -> str | None:
    """Reject image/logo filenames and no-reply addresses that appear in adverts."""
    for hit in EMAIL_RE.findall(value or ""):
        low = hit.lower()
        if BAD_EMAIL_EXT.search(low):
            continue
        if low.startswith(("no-reply", "noreply", "donotreply", "do-not-reply", "logo@", "info@logo")):
            continue
        return hit
    return None


def extract_links(text: str) -> list[str]:
    out: list[str] = []
    for url in URL_RE.findall(text or ""):
        url = url.rstrip(".,;:!?)'\"")
        if url not in out:
            out.append(url)
    return out


def looks_like_advert(text: str, has_photo: bool = False) -> bool:
    """Avoid treating ordinary chat as a job advert."""
    if TRIGGER_RE.search(text or ""):
        return True
    body = TRIGGER_RE.sub("", text or "").strip()
    if has_photo and len(body) < 60:
        return True  # a bare advert screenshot is the common case
    if URL_RE.search(body) and len(body) <= 180:
        return True  # a bare link is treated as "apply to this advert"
    if len(body) < 45:
        return False
    return sum(1 for pat in ADVERT_SIGNALS if pat.search(body)) >= 2


def _html_to_text(html: str) -> tuple[str, str]:
    soup = BeautifulSoup(html, "lxml")
    title = clean_text(soup.title.get_text(" ")) if soup.title else ""
    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "header"]):
        tag.decompose()
    node = soup.find("article") or soup.find("main") or soup.body or soup
    text = clean_text(node.get_text("\n", strip=True))
    return title, text[:9000]


def fetch_link(url: str, cfg: Config) -> tuple[str, str, str]:
    """Return (page_title, page_text, error). Respects robots.txt via HttpClient."""
    try:
        http = HttpClient(cfg)
        res = http.session.get(url, timeout=int(cfg.get("http.timeout_seconds", 25)))
        if res.status_code >= 400:
            return "", "", f"HTTP {res.status_code} from {urlparse(url).netloc}"
        ctype = res.headers.get("content-type", "").lower()
        if "json" in ctype or url.rstrip("/").endswith("/job-listings"):
            try:
                data = res.json()
            except ValueError:
                data = None
            if isinstance(data, dict):
                title = clean_text(str(data.get("title") or ""))
                content = " ".join(
                    clean_text(str(data.get(k) or ""))
                    for k in ("title", "description", "content", "instructions", "how_to_apply", "apply_target")
                )
                return title, content[:9000], ""
        title, text = _html_to_text(res.text)
        if len(text) < 60:
            return title, text, "the page had no readable advert text (possibly JavaScript-only)"
        return title, text, ""
    except Exception as exc:
        return "", "", f"{type(exc).__name__}: {exc}"


def ocr_photo(notifier: Notifier, file_id: str) -> tuple[str, str]:
    """Read a Telegram photo with local RapidOCR. Returns (text, error)."""
    global _ocr_engine
    try:
        data = notifier._call("getFile", {"file_id": file_id}, timeout=20, attempts=2)
        if not data or not data.get("ok"):
            return "", "Telegram getFile failed"
        path = str((data.get("result") or {}).get("file_path") or "").lstrip("/")
        if not path:
            return "", "Telegram returned no photo file path"
        # Bot API download URL is /file/bot<token>/<file_path>, not /bot<token>/file/...
        url = f"https://api.telegram.org/file/bot{notifier.token}/{path}"
        res = requests.get(url, timeout=30)
        if res.status_code >= 400:
            log.warning("Telegram photo download failed: HTTP %s for %s", res.status_code, notifier._safe_error(path))
            return "", f"Telegram refused the photo download (HTTP {res.status_code})"
        res.raise_for_status()
        import numpy as np
        from PIL import Image, ImageOps
        from rapidocr_onnxruntime import RapidOCR

        img = ImageOps.exif_transpose(Image.open(io.BytesIO(res.content))).convert("RGB")
        if _ocr_engine is None:
            _ocr_engine = RapidOCR()
        result, _ = _ocr_engine(np.array(img))
        lines = [clean_text(item[1]) for item in (result or []) if len(item) > 1 and item[1]]
        if not lines:
            return "", "no readable text found in the picture"
        return "\n".join(lines), ""
    except Exception as exc:
        log.warning("photo OCR failed: %s: %s", type(exc).__name__, notifier._safe_error(str(exc)[:220]))
        return "", f"could not read the picture ({type(exc).__name__})"


def _split_title_employer(lines: list[str]) -> tuple[str, str]:
    """Best-effort title/employer extraction from advert lines."""
    title, employer = "", ""
    for line in lines[:12]:
        low = line.lower()
        if re.match(r"^(?:job title|position|vacancy|role|post)\s*:", low):
            title = clean_job_title(re.sub(r"^[^:]+:\s*", "", line, flags=re.I))
            break
        if ROLE_WORD.search(line) and not re.search(r"^(?:how to apply|requirements|qualifications|deadline)", low):
            title = clean_job_title(line)
            break
    if not title and lines:
        title = clean_job_title(lines[0])
    if title and re.search(r"\s*[|–—-]\s*", title):
        parts = [p.strip() for p in re.split(r"\s*[|–—-]\s*", title) if p.strip()]
        if len(parts) >= 2 and not ROLE_WORD.search(parts[-1]) and (
            ORG_SUFFIX.search(parts[-1]) or (parts[-1].isupper() and 2 <= len(parts[-1].split()) <= 7)
        ):
            employer = parts[-1]
            title = clean_job_title(re.sub(r"\s*[|–—-]\s*" + re.escape(parts[-1]) + r"\s*$", "", title))
    for line in lines[:25]:
        if employer:
            break
        low = line.lower()
        m = re.search(r"^(?:employer|organisation|organization|company)\s*:\s*(.+)$", line, re.I)
        if m:
            employer = clean_text(m.group(1))
            break
        if ORG_SUFFIX.search(line) and not re.search(r"apply|cv|deadline|closing|email|qualification|experience", low):
            cand = clean_text(re.sub(r"^(?:at|with|join)\s+", "", line, flags=re.I))
            if (
                3 <= len(cand) <= 90
                and cand.lower() != title.lower()
                and not (title.lower() in cand.lower() and ROLE_WORD.search(cand))
            ):
                employer = cand
                break
    return title or "Advertised Position", employer or "Unknown employer"


def parse_advert(text: str, cfg: Config, source_url: str = "") -> dict[str, Any]:
    """Normalise raw advert text into a listing row compatible with the database."""
    lines = [clean_text(l) for l in (text or "").splitlines() if clean_text(l)]
    body = clean_text(text)[:8000]
    title, employer = _split_title_employer(lines)
    loc = LOCATIONS.search(body)
    location = loc.group(0).title() if loc else "Malawi"
    method, target, how = detect_apply_method(body, "")
    if method == "email":
        target = clean_email(target) or None
        if not target:
            method, target = "unknown", None
    deadline, deadline_phrase = parse_deadline(body, None)
    if deadline is None:
        days = int(cfg.get("matching.default_deadline_days", 14))
        deadline = datetime.now(timezone.utc) + timedelta(days=days)
        deadline_phrase = f"no deadline published; assumed {days} days after posting"
    instructions = how or ("\n".join(l for l in lines if re.search(r"(?i)how to apply|send your cv|attach", l))[:1500] or None)
    flags = detect_scam(cfg, title, body, employer, target)
    ext = hashlib.sha256(re.sub(r"\s+", " ", body.lower()).encode("utf-8")).hexdigest()[:20]
    return {
        "source_key": "telegram",
        "external_id": ext,
        "fingerprint": database.fingerprint(employer, title, location),
        "url": source_url or "",
        "title": title,
        "employer": employer,
        "location": location,
        "posted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "deadline": deadline.isoformat(timespec="seconds"),
        "deadline_text": deadline_phrase,
        "description": body,
        "apply_method": method,
        "apply_target": target,
        "instructions": instructions,
        "status": "new",
        "scam_flags": flags,
        "first_seen_at": database.now_iso(),
        "last_seen_at": database.now_iso(),
    }


def _norm(value: str) -> str:
    words = [w for w in re.sub(r"[^a-z0-9 ]", " ", (value or "").lower()).split() if w not in CORP_STOP]
    return " ".join(words)


def _title_key(title: str, employer: str = "") -> str:
    """Strip a repeated employer / location suffix from scraped titles before comparing."""
    parts = [p.strip() for p in re.split(r"\s*(?:\||–|—|\s-\s)\s*", title or "") if p.strip()]
    if len(parts) > 1 and (ORG_SUFFIX.search(parts[-1]) or _norm(employer) in _norm(parts[-1])):
        parts.pop()
    return _norm(parts[0] if parts else "")


def already_applied(db: Database, row: dict[str, Any]) -> bool:
    """Stop repeat applications when an advert is re-posted with slight wording changes."""
    if int(row.get("id", 0)) in db.already_applied_listing_ids():
        return True
    title, employer = _title_key(row.get("title", ""), row.get("employer", "")), _norm(row.get("employer", ""))
    target = (row.get("apply_target") or "").lower()
    if not title:
        return False
    sql = (
        "SELECT l.title, l.employer, l.apply_target, a.status "
        "FROM applications a JOIN listings l ON l.id=a.listing_id "
        "WHERE a.status IN ('sent','awaiting_approval','approved','dry_run')"
    )
    for r in db.conn.execute(sql).fetchall():
        sent_title = _title_key(r["title"], r["employer"])
        if sent_title == title and (
            (target and (r["apply_target"] or "").lower() == target)
            or (employer and _norm(r["employer"]) == employer)
            or not target
        ):
            return True
    return False


def handle_telegram_message(
    cfg: Config,
    db: Database,
    notifier: Notifier,
    *,
    text: str = "",
    caption: str = "",
    photo_file_id: str = "",
    sender_id: str = "",
) -> str | None:
    """Process one advert message from the authorised user; return a short status or None."""
    if sender_id and str(sender_id) != str(cfg.telegram_approver_id or ""):
        return None
    raw = "\n".join(p for p in (text or "", caption or "") if p).strip()
    photo_text, photo_err = ocr_photo(notifier, photo_file_id) if photo_file_id else ("", "")
    combined = "\n".join(p for p in (raw, photo_text) if p).strip()
    if not combined and not photo_err:
        return None
    if not (TRIGGER_RE.search(raw) or looks_like_advert(combined, bool(photo_file_id))):
        return None

    forced = bool(TRIGGER_RE.search(raw))
    page_title, page_text, link_errors = "", "", []
    links = extract_links(combined)
    for url in links[:2]:
        t, content, err = fetch_link(url, cfg)
        if err:
            link_errors.append(err)
        else:
            page_title = page_title or t
            page_text += f"\n\n{content}"
    if photo_err and not page_text and len(combined) < 60:
        return f"I could not read that advert: {photo_err}. Please paste the text or a link."
    if links and not page_text and not photo_text and len(combined) < 80:
        return "I could not open that link: " + "; ".join(link_errors[:2]) + ". Paste the advert text instead."

    source_url = links[0] if links else ""
    if page_title and not ROLE_WORD.search(combined.splitlines()[0] if combined.splitlines() else ""):
        combined = f"{page_title}\n{combined}"
    combined = (combined + page_text)[:14000]
    row = parse_advert(combined, cfg, source_url)
    from app.main import load_profile
    profile = load_profile(cfg)
    matcher = Matcher(cfg, profile)

    verdict = matcher.filter(row)
    if not verdict.keep:
        notifier.send(
            "intake_rejected",
            f"Skipped Telegram advert — {row['title']}",
            f"{verdict.reason}\nNothing was drafted or sent.",
            severity="warning",
        )
        return f"Skipped “{row['title']}”: {verdict.reason}"

    result = matcher.score(row)
    threshold = int(cfg.get("matching.score_threshold", 65))
    # A user who deliberately sends an advert gets a draft for approval even on
    # a borderline score; safety filters and the Approve button still gate sending.
    intake_floor = min(threshold, int(cfg.get("sending.telegram_intake_min_score", 45)))
    listing_id, created = db.upsert_listing(row)
    listing = db.listing(listing_id) or row
    listing["id"] = listing_id
    listing["score"] = result.score
    db.set_listing(listing_id, score=result.score, score_reason=result.reason, score_engine=result.engine)

    if not created or already_applied(db, listing):
        db.set_listing(listing_id, status="skipped", skip_reason="Duplicate of an advert already applied to")
        return f"Already applied to “{row['title']}” — nothing sent."
    if result.score < intake_floor and not forced:
        db.set_listing(listing_id, status="skipped", skip_reason=f"score {result.score} below threshold {threshold}")
        return f"“{row['title']}” scored {result.score}/{threshold} — skipped. Send /apply to override."

    if row["apply_method"] != "email":
        db.set_listing(listing_id, status="manual_action", skip_reason=f"Application channel is {row['apply_method']}")
        if row["apply_method"] == "whatsapp":
            notifier.whatsapp_job(listing, whatsapp_message(cfg, profile, listing))
        else:
            notifier.form_job(listing, row.get("instructions") or "Apply through the employer's own channel.")
        return f"“{row['title']}” needs manual action (channel: {row['apply_method']}); nothing was emailed."

    cap = int(cfg.get("sending.daily_cap", 10))
    now_utc = datetime.now(timezone.utc)
    local_day_start = now_utc.replace(hour=22, minute=0, second=0, microsecond=0)
    if now_utc.hour < 22:
        local_day_start -= timedelta(days=1)
    day_start = local_day_start.isoformat(timespec="seconds")
    already = db.sent_today_count(day_start)
    awaiting = db.active_drafts_since(day_start)
    if already + awaiting >= cap:
        db.set_listing(listing_id, status="queued")
        return f"Daily cap {cap} reached — “{row['title']}” saved for the next window."

    writer = Writer(cfg, profile, load_style_samples(cfg))
    try:
        letter = writer.compose(listing)
    except Exception as exc:
        reason = f"Draft quality check failed: {type(exc).__name__}: {exc}"
        db.set_listing(listing_id, status="failed", skip_reason=reason)
        notifier.error(f"Telegram advert could not be drafted — {row['title']}", reason)
        return f"Could not draft “{row['title']}”: {exc}"

    auto = cfg.approval_mode == "B" and result.score >= int(cfg.get("matching.auto_send_threshold", 100))
    app_id = db.create_application(
        listing_id=listing_id,
        subject=letter.subject,
        body_text=letter.body,
        attachments=letter.attachments,
        status="approved" if auto else "awaiting_approval",
        approval_mode=cfg.approval_mode,
        decision_note="Auto-approved by score threshold" if auto else None,
        score_snapshot=result.score,
        scheduled_for=malawi_now().isoformat() if auto else next_slot(cfg, awaiting).isoformat(),
        dry_run=1 if cfg.dry_run else 0,
    )
    db.set_listing(listing_id, status="queued")
    db.audit("application.drafted", "application",
             {"subject": letter.subject, "engine": letter.engine, "via": "telegram",
              "attachments": letter.attachments, "compliance": letter.compliance_notes, "auto": auto}, app_id)
    if auto:
        notifier.send(
            "intake_auto",
            f"Auto-approved from Telegram - {row['title']}",
            f"Score {result.score} >= {cfg.get('matching.auto_send_threshold', 100)} | To: {row['apply_target']}\n"
            f"Draft #{app_id} is approved and will be sent automatically.",
            severity="success",
        )
        return f"Draft #{app_id} auto-approved (score {result.score}) - will send automatically."
    notifier.approval_request(app_id, listing, letter)
    notifier.send(
        "intake_drafted",
        f"Drafted from Telegram — {row['title']}",
        f"Score {result.score} | To: {row['apply_target']}\n"
        f"Draft #{app_id} is waiting above. Tap ✅ Approve & send to email it.",
        severity="success",
    )
    return f"Draft #{app_id} ready for “{row['title']}” (score {result.score}) — tap ✅ Approve & send."
