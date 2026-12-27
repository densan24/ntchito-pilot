"""Ntchito Pilot — orchestrator.

    python -m app.main status        show config, documents and credential health
    python -m app.main scrape        stage (a)+(h): pull listings, dedupe, store
    python -m app.main match         stage (b)+(c): filter and score what is new
    python -m app.main draft         stage (d): write letters, respect cap/window
    python -m app.main send          stage (e): send approved drafts (or dry-run)
    python -m app.main pipeline      the whole daily job: scrape+match+draft+send+notify
    python -m app.main replies       stage (i): scan Gmail for answers
    python -m app.main summary       stage (f): send the daily summary now
    python -m app.main approvals     wait for Telegram approve/reject taps

Everything is idempotent: running `pipeline` twice in a day will not apply to the
same listing twice, and it will not exceed sending.daily_cap.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.config import ROOT, Config, load_config
from app.database import Database
from app.documents import build_profile, check_documents, whatsapp_message
from app.gmail_auth import token_health
from app.matcher import Matcher
from app.notifier import Notifier
from app.reply_monitor import ReplyMonitor
from app.scrapers import ALL_SCRAPERS, ScraperError, SourceBlocked
from app.sender import GmailSender, inside_window, malawi_now, next_slot
from app.writer import Writer, load_style_samples

log = logging.getLogger("jobbot")


def setup_logging(verbose: bool = False) -> None:
    log_dir = ROOT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_dir / f"jobbot-{datetime.now():%Y%m%d}.log", encoding="utf-8"),
        ],
    )


def load_profile(cfg: Config) -> dict[str, Any]:
    if cfg.profile_json.exists():
        return json.loads(cfg.profile_json.read_text(encoding="utf-8"))
    log.warning("profile.json missing — generating it now (review it afterwards)")
    profile = build_profile(cfg)
    cfg.profile_json.parent.mkdir(parents=True, exist_ok=True)
    cfg.profile_json.write_text(json.dumps(profile, indent=2), encoding="utf-8")
    return profile


# --------------------------------------------------------------------- stages

def cmd_status(cfg: Config, db: Database, notifier: Notifier) -> int:
    report = check_documents(cfg)
    ok_window, reason = inside_window(cfg)
    lines = [
        "Ntchito Pilot — status",
        f"  database          : {cfg.db_path} ({'exists' if cfg.db_path.exists() else 'will be created'})",
        f"  profile.json      : {'present' if cfg.profile_json.exists() else 'MISSING -> run: python -m app.documents parse'}",
        f"  CV for sending    : {'present' if cfg.cv_pdf.exists() else 'MISSING -> sending is blocked'}",
        f"  documents present : {len(report['present'])} | missing: {len(report['missing'])}",
        f"  LLM                : {cfg.llm_provider} / {cfg.llm_model} — {'key set' if cfg.llm_key else 'NO key -> heuristic scoring + local advert-aware cover letters'}",
        f"  Telegram          : {'ready' if notifier.enabled else 'NOT SET -> notifications stay local'}",
        f"  Gmail token       : {token_health(cfg)[1]}",
        f"  Gmail sender      : {cfg.gmail_address or 'MISSING -> set GMAIL_ADDRESS'}",
        f"  Email channel     : {cfg.get('sending.channel', 'gmail')}",
        f"  approval mode     : {cfg.approval_mode} ({'approve each draft' if cfg.approval_mode == 'A' else 'auto-send high scores'})",
        f"  dry run           : {cfg.dry_run}",
        f"  daily cap         : {cfg.get('sending.daily_cap')} | window {cfg.get('sending.window_start')}-{cfg.get('sending.window_end')} {cfg.get('sending.timezone')}",
        f"  Malawi time now   : {malawi_now():%a %H:%M} | inside window: {ok_window} ({reason})",
        f"  listing counts    : {db.counts()}",
    ]
    if report["missing"]:
        lines.append("  MISSING DOCUMENTS : " + ", ".join(m["path"] for m in report["missing"]))
    print("\n".join(lines))
    return 0


def cmd_scrape(cfg: Config, db: Database, notifier: Notifier) -> int:
    run_id = db.start_run("scrape")
    lines: list[str] = []
    stats = {"found": 0, "new": 0, "duplicates": 0}
    errors: list[str] = []

    # Gmail-backed sources need a valid OAuth token. A testing-mode refresh
    # token expires after 7 days; skip quietly (one notice a week) instead of
    # hammering Google and Telegram with the same error every cycle.
    token_status, token_detail = token_health(cfg)
    if token_status != "ok":
        for scraper_cls in ALL_SCRAPERS:
            if scraper_cls.key == "linkedin_email" and scraper_cls(cfg).enabled:
                today = datetime.now(timezone.utc).date()
                try:
                    last = datetime.fromisoformat(db.get_state("skipped_notice_linkedin_email") or "2000-01-01").date()
                except ValueError:
                    last = datetime(2000, 1, 1).date()
                if (today - last).days >= 7:
                    db.set_state("skipped_notice_linkedin_email", today.isoformat())
                    notifier.send("source_skipped", "Gmail authorization needed", token_detail, severity="warning")
                break

    for scraper_cls in ALL_SCRAPERS:
        scraper = scraper_cls(cfg)
        if not scraper.enabled or (scraper.key == "linkedin_email" and token_status != "ok"):
            if scraper.enabled:
                lines.append(f"{scraper.key}: SKIPPED — {token_detail}")
            else:
                lines.append(f"{scraper.key}: disabled")
            continue
        try:
            items = scraper.run()
        except SourceBlocked as exc:  # the site says no (or needs a key): skip it, tell you at most once a week
            lines.append(f"{scraper.key}: SKIPPED — {exc}")
            log.warning("scraper %s skipped: %s", scraper.key, exc)
            today = datetime.now(timezone.utc).date()
            try:
                last = datetime.fromisoformat(db.get_state(f"skipped_notice_{scraper.key}") or "2000-01-01").date()
            except ValueError:
                last = datetime(2000, 1, 1).date()
            if (today - last).days >= 7:
                db.set_state(f"skipped_notice_{scraper.key}", today.isoformat())
                notifier.send("source_skipped", f"Source skipped — {scraper.name}", str(exc), severity="info")
            continue
        except ScraperError as exc:
            errors.append(str(exc))
            lines.append(f"{scraper.key}: FAILED — {exc}")
            log.error("scraper %s failed: %s", scraper.key, exc)
            notifier.error(f"Scraper error — {scraper.name}", str(exc))
            continue
        except Exception as exc:  # never fail silently
            errors.append(f"{scraper.key}: {type(exc).__name__}: {exc}")
            lines.append(f"{scraper.key}: FAILED — {exc}")
            notifier.error(f"Scraper error — {scraper.name}", f"{type(exc).__name__}: {exc}")
            continue

        stats["found"] += len(items)
        created_here = 0
        for item in items:
            row = {
                "source_key": item.source_key,
                "external_id": item.external_id,
                "fingerprint": __import__("app.database", fromlist=["fingerprint"]).fingerprint(item.employer, item.title, item.location),
                "url": item.url,
                "title": item.title,
                "employer": item.employer,
                "location": item.location,
                "posted_at": item.posted_at.isoformat() if item.posted_at else None,
                "deadline": item.deadline.isoformat() if item.deadline else None,
                "deadline_text": item.deadline_text,
                "description": item.description,
                "apply_method": item.apply_method,
                "apply_target": item.apply_target,
                "instructions": item.instructions,
                "scam_flags": item.scam_flags,
            }
            _, created = db.upsert_listing(row)
            if created:
                created_here += 1
                stats["new"] += 1
                db.audit("listing.created", "listing", {"title": item.title, "source": item.source_key})
            else:
                stats["duplicates"] += 1
        lines.append(f"{scraper.key}: {len(items)} fetched, {created_here} new")

    expired = db.expire_stale()
    stats["expired"] = expired
    lines.append(f"expiry sweep: {expired} listing(s) marked expired")
    db.finish_run(run_id, "error" if errors and stats["new"] == 0 else ("partial" if errors else "ok"), stats, "\n".join(lines),
                  "; ".join(errors) or None)
    print("\n".join(lines))
    return 1 if errors and stats["new"] == 0 else 0


def cmd_match(cfg: Config, db: Database, notifier: Notifier) -> int:
    profile = load_profile(cfg)
    matcher = Matcher(cfg, profile)
    run_id = db.start_run("match")
    lines: list[str] = []
    stats = {"scored": 0, "matched": 0, "skipped": 0, "flagged": 0}

    for row in db.listings_by_status(("new",), limit=300):
        verdict = matcher.filter(row)
        if not verdict.keep:
            db.set_listing(int(row["id"]), status=verdict.status, skip_reason=verdict.reason)
            stats["flagged" if verdict.status == "flagged" else "skipped"] += 1
            lines.append(f"skip  {row['title']}: {verdict.reason}")
            if verdict.status == "flagged" and cfg.get("notifications.notify_on_scam", True):
                notifier.send("scam", f"Probable scam listing — {row['employer']}",
                              f"{row['title']}\n{verdict.reason}\nNothing was sent.", severity="warning")
            continue
        result = matcher.score(row)
        threshold = int(cfg.get("matching.score_threshold", 62))
        db.set_listing(int(row["id"]), score=result.score, score_reason=result.reason, score_engine=result.engine,
                       status="matched" if result.score >= threshold else "skipped",
                       skip_reason=None if result.score >= threshold else f"score {result.score} below threshold {threshold}")
        stats["scored"] += 1
        stats["matched" if result.score >= threshold else "skipped"] += 1
        lines.append(f"{result.score:3} {result.engine:12} {row['title']} — {result.reason}")

    db.finish_run(run_id, "ok", stats, "\n".join(lines))
    print("\n".join(lines))
    return 0


def cmd_draft(cfg: Config, db: Database, notifier: Notifier) -> int:
    profile = load_profile(cfg)
    writer = Writer(cfg, profile, load_style_samples(cfg))
    matcher = Matcher(cfg, profile)
    run_id = db.start_run("draft")
    lines: list[str] = []
    cap = int(cfg.get("sending.daily_cap", 10))
    expired = db.expire_stale()
    if expired:
        lines.append(f"expiry sweep: {expired} listing(s) marked expired")
    # Malawi is UTC+2: local midnight is 22:00 UTC on the previous day.
    now_utc = datetime.now(timezone.utc)
    local_day_start = now_utc.replace(hour=22, minute=0, second=0, microsecond=0)
    if now_utc.hour < 22:
        local_day_start -= timedelta(days=1)
    day_start = local_day_start.isoformat(timespec="seconds")
    already = db.sent_today_count(day_start)
    # "queued" listings are waiting to be drafted, NOT drafts already made.
    # Counting them against the cap permanently blocked drafting once any
    # listing was queued. Count real unsent applications instead.
    awaiting = db.active_drafts_since(day_start)
    room = max(0, cap - already - awaiting)
    lines.append(f"cap {cap}/day — {already} sent today, {awaiting} unsent draft(s) awaiting approval/send, {room} new slot(s)")

    threshold = int(cfg.get("matching.score_threshold", 62))
    handled = db.already_applied_listing_ids()
    candidates = [r for r in db.listings_by_status(("matched", "queued"), limit=300)
                  if (r.get("score") or 0) >= threshold and int(r["id"]) not in handled]
    candidates.sort(key=lambda r: (-(r.get("score") or 0), int(r["id"])))

    created = 0
    for row in candidates:
        method = row.get("apply_method")
        if method == "email":
            target = str(row.get("apply_target") or "").strip()
            if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}", target):
                db.set_listing(int(row["id"]), status="manual_action",
                               skip_reason="Unclear application email address — manual action required")
                lines.append(f"email target unclear -> notified, NOT drafted: {row['title']} ({target or 'blank'})")
                notifier.form_job(row, "The application email address on the advert could not be read clearly. "
                                       "Open the listing and apply through the employer's own channel.")
                continue
        if method == "whatsapp":
            db.set_listing(int(row["id"]), status="manual_action")
            message = whatsapp_message(cfg, profile, row)
            if cfg.get("notifications.notify_on_whatsapp_job", True):
                notifier.whatsapp_job(row, message)
            lines.append(f"whatsapp -> notified, NOT sent: {row['title']}")
            continue
        if method in ("web_form", "portal", "post", "unknown"):
            db.set_listing(int(row["id"]), status="manual_action",
                           skip_reason=f"Application channel is {method} — manual action required")
            if cfg.get("notifications.notify_on_form_job", True):
                notifier.form_job(row, (row.get("instructions") or row.get("skip_reason") or "Open the listing and apply through the employer's own page."))
            lines.append(f"{method} -> notified, NOT auto-filled: {row['title']}")
            continue
        if created >= room:
            db.set_listing(int(row["id"]), status="queued")
            lines.append(f"cap reached -> queued for the next window: {row['title']} (score {row['score']})")
            continue
        if not cfg.cv_pdf.exists():
            db.set_listing(int(row["id"]), status="failed", skip_reason="No CV PDF on disk — sender refuses")
            notifier.error("No CV on disk", f"{cfg.cv_pdf} is missing. Nothing will be drafted until you add it.")
            lines.append("BLOCKED: CV PDF missing")
            break

        try:
            letter = writer.compose(row)
        except Exception as exc:
            reason = f"Draft quality check failed: {type(exc).__name__}: {exc}"
            db.set_listing(int(row["id"]), status="failed", skip_reason=reason)
            notifier.error(f"Application draft failed — {row['title']}", reason)
            lines.append(f"FAILED draft {row['title']}: {reason}")
            continue

        auto = cfg.approval_mode == "B" and (row.get("score") or 0) >= int(cfg.get("matching.auto_send_threshold", 100))
        app_id = db.create_application(
            listing_id=int(row["id"]),
            subject=letter.subject,
            body_text=letter.body,
            attachments=letter.attachments,
            status="approved" if auto else "awaiting_approval",
            approval_mode=cfg.approval_mode,
            score_snapshot=row.get("score"),
            scheduled_for=next_slot(cfg, created).isoformat(),
            dry_run=1 if cfg.dry_run else 0,
        )
        db.set_listing(int(row["id"]), status="queued")
        db.audit("application.drafted", "application",
                 {"subject": letter.subject, "engine": letter.engine, "attachments": letter.attachments,
                  "compliance": letter.compliance_notes}, app_id)
        created += 1
        lines.append(
            f"drafted #{app_id} ({letter.engine}) score={row.get('score')} -> {row['apply_target']} | "
            f"email {len(letter.body.split())} words | "
            + (f"cover letter {len(letter.cover_letter_body.split())} words ({letter.cover_letter_pdf})"
               if letter.cover_letter_pdf else "cover letter not requested")
        )
        if letter.compliance_notes:
            lines.append(f"    notes: {'; '.join(letter.compliance_notes)}")
        if not auto and cfg.approval_mode == "A":
            notifier.approval_request(app_id, row, letter)

    db.finish_run(run_id, "ok", {"drafted": created, "room": room, "cap": cap}, "\n".join(lines))
    print("\n".join(lines))
    return 0


def is_expired(listing: dict[str, Any]) -> bool:
    """True when a listing's deadline has passed or it was swept as expired."""
    if listing.get("status") == "expired":
        return True
    deadline = listing.get("deadline")
    if not deadline:
        return False
    try:
        dl = datetime.fromisoformat(str(deadline))
        if dl.tzinfo is None:
            dl = dl.replace(tzinfo=timezone.utc)
        return dl < datetime.now(timezone.utc)
    except ValueError:
        return False


def cmd_send(cfg: Config, db: Database, notifier: Notifier) -> int:
    sender = GmailSender(cfg, db, notifier)
    run_id = db.start_run("send")
    lines: list[str] = []
    ok_window, reason = inside_window(cfg)
    lines.append(f"window: {ok_window} ({reason})")

    sent = 0
    cap = int(cfg.get("sending.daily_cap", 10))
    # Malawi is UTC+2: local midnight is 22:00 UTC on the previous day.
    now_utc = datetime.now(timezone.utc)
    local_day_start = now_utc.replace(hour=22, minute=0, second=0, microsecond=0)
    if now_utc.hour < 22:
        local_day_start -= timedelta(days=1)
    already = db.sent_today_count(local_day_start.isoformat(timespec="seconds"))

    queue = [
        a for a in db.applications_since(hours=168)
        if a.get("status") == "approved" or (a.get("status") == "dry_run" and not cfg.dry_run)
    ]
    tapped = lambda a: bool(cfg.get("sending.send_on_approve", True)) and str(a.get("decision_note") or "").startswith(("Approved from Telegram", "Auto-approved"))
    queue.sort(key=lambda a: (not tapped(a), -(a.get("score_snapshot") or 0)))
    for app in queue:
        if sent + already >= cap:
            lines.append(f"daily cap {cap} reached — {len(queue) - sent} application(s) deferred to the next window")
            break
        if not cfg.dry_run:
            last_live_send = db.get_state("last_live_send_at")
            if last_live_send:
                try:
                    last_dt = datetime.fromisoformat(last_live_send)
                    if last_dt.tzinfo is None:
                        last_dt = last_dt.replace(tzinfo=timezone.utc)
                    gap = (timedelta(seconds=int(cfg.get("sending.approved_gap_seconds", 60))) if tapped(app)
                           else timedelta(minutes=int(cfg.get("sending.min_spacing_minutes", 35))))
                    if datetime.now(timezone.utc) < last_dt + gap:
                        lines.append(f"WAIT — {int(gap.total_seconds() // 60)}-minute spacing after the previous live email has not elapsed")
                        break
                except ValueError:
                    lines.append("WARNING — invalid last_live_send_at state; holding the queue for safety")
                    break
        listing = db.listing(int(app["listing_id"]))
        if not listing:
            continue
        if is_expired(listing):
            db.set_application(int(app["id"]), status="failed",
                               decision_note="Listing deadline passed before sending")
            lines.append(f"HELD #{app['id']} — deadline passed before sending: {app['subject']}")
            continue
        scheduled_for = app.get("scheduled_for")
        if scheduled_for and not tapped(app):
            try:
                due = datetime.fromisoformat(scheduled_for)
                if due.tzinfo is None:
                    due = due.replace(tzinfo=timezone(timedelta(hours=2)))
                if due > datetime.now(timezone.utc):
                    lines.append(f"WAIT #{app['id']} scheduled for {due.isoformat()}")
                    continue
            except ValueError:
                lines.append(f"WARNING #{app['id']} has invalid scheduled_for; holding for safety")
                continue
        result = sender.send(app, listing)
        lines.append(f"{'SENT' if result.ok else 'HELD'} #{app['id']} {app['subject']} — {result.detail}")
        if result.ok:
            sent += 1
            if not result.dry_run:
                db.set_state("last_live_send_at", datetime.now(timezone.utc).isoformat(timespec="seconds"))
            notifier.send("application_sent", f"Application {'recorded (dry run)' if result.dry_run else 'sent'}",
                          f"{app['subject']}\nTo: {listing.get('apply_target')}\nMessage id: {result.message_id}",
                          severity="success" if not result.dry_run else "info")
    db.finish_run(run_id, "ok", {"sent": sent, "cap": cap}, "\n".join(lines))
    print("\n".join(lines))
    return 0


def apply_decision(cfg: Config, db: Database, notifier: Notifier, action: str, app_id: int, lines: list[str] | None = None) -> None:
    app = db.application(app_id)
    if not app:
        return
    if app.get("status") != "awaiting_approval":
        notifier.send(
            "approval_ignored",
            f"Old approval button ignored for draft #{app_id}",
            f"Current application status is {app.get('status')}. No change was made.",
            severity="warning",
        )
        return
    listing = db.listing(int(app["listing_id"]))
    if action == "approve" and (not listing or is_expired(listing)):
        db.set_application(app_id, status="failed", decision_note="Listing expired before approval")
        notifier.send(
            "approval_expired",
            f"Draft #{app_id} is too late to send",
            "The deadline on this advert has already passed, so this draft was not sent.",
            severity="warning",
        )
        return
    if action == "approve":
        fields: dict[str, Any] = {"status": "approved", "decision_note": "Approved from Telegram"}
        if cfg.get("sending.send_on_approve", True):
            fields["scheduled_for"] = malawi_now().isoformat()  # due now: no waiting for a random slot
        db.set_application(app_id, **fields)
        db.audit("application.approved", "application", {"subject": app["subject"], "via": "telegram"}, app_id, actor="user")
    else:
        db.set_application(app_id, status="rejected", decision_note="Rejected from Telegram")
        db.audit("application.rejected", "application", {"subject": app["subject"], "via": "telegram"}, app_id, actor="user")
    if lines is not None:
        lines.append(f"{action} #{app_id}")


def _cmd_text(cfg: Config, db: Database, text: str) -> str | None:
    t = (text or "").strip().lower()
    if not t.startswith("/"):
        return None
    cmd = t.split()[0].split("@")[0]
    if cmd in ("/start", "/help"):
        return ("Send me a job advert as pasted text, a link, or a screenshot (caption /apply optional).\n"
                "I draft it, pick only the documents the advert asks for, and send you an approval/result message.\n\n"
                "Commands:\n/status - bot status\n/sent - recent sent applications\n/replies - answered/interview/rejection updates\n/pending - drafts waiting/approved")
    if cmd == "/status":
        ok, reason = inside_window(cfg)
        counts = db.counts()
        pending = db.conn.execute("SELECT COUNT(*) FROM applications WHERE status IN ('awaiting_approval','approved','draft')").fetchone()[0]
        return (f"Mode: {cfg.approval_mode} (auto-send >= {cfg.get('matching.auto_send_threshold', 100)})\n"
                f"Dry run: {cfg.dry_run} | Cap: {cfg.get('sending.daily_cap')} | Window: {ok} ({reason})\n"
                f"Pending drafts: {pending}\nListings: {counts}")
    if cmd == "/sent":
        rows = db.conn.execute("SELECT a.id,a.status,a.sent_at,l.title,l.employer,l.apply_target FROM applications a JOIN listings l ON l.id=a.listing_id WHERE a.status IN ('sent','interview','rejected_by_employer','replied') ORDER BY a.id DESC LIMIT 15").fetchall()
        if not rows: return "No sent applications yet."
        lines = ["Recent sent applications:"]
        for r in rows:
            d=dict(r); when=(d.get('sent_at') or '')[:16].replace('T',' ')
            lines.append(f"#{d['id']} {d['status']} | {d['title']} | {d['employer']} | {d.get('apply_target') or ''} | {when}")
        return "\n".join(lines)[:3900]
    if cmd == "/replies":
        rows = db.conn.execute("SELECT a.id,a.status,a.reply_status,a.reply_at,a.reply_snippet,l.title,l.employer FROM applications a JOIN listings l ON l.id=a.listing_id WHERE a.reply_status IS NOT NULL AND a.reply_status != '' AND a.reply_status != 'none' ORDER BY a.id DESC LIMIT 15").fetchall()
        if not rows: return "No replied/answered applications detected yet. (Replies are scanned from Gmail every few hours.)"
        lines = ["Answered applications:"]
        for r in rows:
            d=dict(r); when=(d.get('reply_at') or '')[:16].replace('T',' '); snippet=(d.get('reply_snippet') or '').strip().replace('\n',' ')[:220]
            lines.append(f"#{d['id']} {d.get('reply_status')} | {d['title']} | {d['employer']} | {when}\n{snippet}")
        return "\n".join(lines)[:3900]
    if cmd == "/pending":
        rows = db.conn.execute("SELECT a.id,a.status,a.score_snapshot,l.title,l.employer,l.apply_target FROM applications a JOIN listings l ON l.id=a.listing_id WHERE a.status IN ('awaiting_approval','approved','draft') ORDER BY a.id DESC LIMIT 20").fetchall()
        if not rows: return "No pending drafts."
        lines = ["Pending drafts:"]
        for r in rows:
            d=dict(r); lines.append(f"#{d['id']} {d['status']} score={d.get('score_snapshot')} | {d['title']} | {d['employer']}")
        return "\n".join(lines)[:3900]
    return None


def on_telegram_message(cfg: Config, db: Database, notifier: Notifier, **fields: Any) -> None:
    """Reply to bot commands or a pasted advert / link / photo from the authorised Telegram user."""
    from app import telegram_intake
    sender_id = str(fields.get("sender_id") or "")
    if sender_id and str(sender_id) != str(cfg.telegram_approver_id or ""):
        return
    cmd_reply = _cmd_text(cfg, db, str(fields.get("text") or ""))
    if cmd_reply:
        notifier.send("bot_command", "Bot", cmd_reply, severity="info")
        return
    reply = telegram_intake.handle_telegram_message(cfg, db, notifier, **fields)
    if reply:
        notifier.send("intake_reply", "Telegram advert", reply, severity="info")


def cmd_approvals(cfg: Config, db: Database, notifier: Notifier, minutes: int) -> int:
    lines: list[str] = []
    decisions = notifier.poll_approvals(
        timeout_seconds=minutes * 60,
        on_decision=lambda action, app_id: apply_decision(cfg, db, notifier, action, app_id, lines),
        on_message=lambda **fields: on_telegram_message(cfg, db, notifier, **fields),
    )
    print("\n".join(lines) or f"no decisions received in {minutes} minute(s)")
    return 0 if decisions else 2


def cmd_intake(cfg: Config, db: Database, notifier: Notifier, seconds: int = 45) -> int:
    """One-shot Telegram check: handle pasted adverts/links/photos and button taps,
    then send approved drafts. Used by scheduled GitHub Actions runs."""
    decided: list[str] = []

    def on_decision(action: str, app_id: int) -> None:
        apply_decision(cfg, db, notifier, action, app_id)
        decided.append(action)

    notifier.poll_approvals(
        timeout_seconds=seconds,
        on_decision=on_decision,
        on_message=lambda **fields: on_telegram_message(cfg, db, notifier, **fields),
    )
    if "approve" in decided:
        cmd_send(cfg, db, notifier)
    return 0


def cmd_autopilot(cfg: Config, db: Database, notifier: Notifier) -> int:
    """Runs forever: finds jobs every few hours, drafts letters, sends them to Telegram, and emails each one
    as soon as you tap Approve. Start it once (AUTOPILOT.bat) and leave it running."""
    import socket
    import time

    lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)  # only one autopilot may run at a time
    try:
        lock.bind(("127.0.0.1", 47653))
    except OSError:
        print("Autopilot is already running. Nothing to do.")
        return 3

    every = float(cfg.get("scheduling.scrape_every_hours", 4)) * 3600
    replies_every = float(cfg.get("scheduling.reply_check_every_hours", 3)) * 3600
    last_cycle = last_replies = last_flush = 0.0
    summary_day = ""
    print("Autopilot running. Leave this window open (or minimised). Press Ctrl+C to stop.")
    notifier.send("autopilot", "Autopilot started", "Drafts will arrive here. Tap Approve and the email is sent right away.", severity="info")

    def safe(name: str, fn: Any) -> None:
        try:
            fn(cfg, db, notifier)
        except Exception as exc:  # one failing step must never stop the loop
            log.exception("autopilot %s failed", name)
            notifier.error(f"Autopilot step failed — {name}", f"{type(exc).__name__}: {exc}")

    def approved_waiting() -> bool:
        return any(a.get("status") == "approved" for a in db.applications_since(hours=168))

    while True:
        try:
            now = time.time()
            if now - last_cycle >= every:
                safe("scrape", cmd_scrape)
                safe("match", cmd_match)
                safe("draft", cmd_draft)
                last_cycle = time.time()
            if cfg.token_path.exists() and now - last_replies >= replies_every:
                safe("replies", cmd_replies)
                last_replies = time.time()
            today = f"{malawi_now():%Y-%m-%d}"
            summary_at = str(cfg.get("scheduling.daily_summary_time", "17:30"))
            if summary_day != today and f"{malawi_now():%H:%M}" >= summary_at:
                safe("summary", cmd_summary)
                summary_day = today
            if approved_waiting() and time.time() - last_flush >= 120 and inside_window(cfg)[0]:
                safe("send", cmd_send)
                last_flush = time.time()
            started = time.time()
            decided: list[str] = []

            def on_decision(action: str, app_id: int) -> None:
                apply_decision(cfg, db, notifier, action, app_id)
                decided.append(action)

            notifier.poll_approvals(
                timeout_seconds=60,
                on_decision=on_decision,
                on_message=lambda **fields: on_telegram_message(cfg, db, notifier, **fields),
            )
            if "approve" in decided:
                safe("send", cmd_send)
                last_flush = time.time()
            if time.time() - started < 5:  # Telegram off or unreachable: do not spin
                time.sleep(20)
        except KeyboardInterrupt:
            print("Autopilot stopped.")
            return 0
        except Exception as exc:
            log.exception("autopilot loop error: %s", exc)
            time.sleep(60)


def cmd_replies(cfg: Config, db: Database, notifier: Notifier) -> int:
    token_status, token_detail = token_health(cfg)
    if token_status != "ok":
        print(token_detail)
        return 0
    monitor = ReplyMonitor(cfg, db, notifier)
    run_id = db.start_run("reply_monitor")
    stats = monitor.run(days=int(cfg.get("scheduling.reply_lookback_days", 7)))
    db.finish_run(run_id, "ok", stats, json.dumps(stats))
    print(stats)
    return 0


def cmd_telegram_test(cfg: Config, db: Database, notifier: Notifier) -> int:
    if not notifier.enabled:
        print("Telegram not configured. Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env.")
        return 2
    health = notifier.health_check()
    if not health.get("ok"):
        print(health.get("detail", "Telegram API unavailable"))
        return 3
    delivered = notifier.send(
        "test", "Ntchito Pilot Telegram test",
        f"Connected to @{health.get('username')}. This is a test notification for Daniel.",
        severity="success",
    )
    print(f"Telegram bot @{health.get('username')} — {'message delivered' if delivered else 'delivery failed'}")
    return 0 if delivered else 3


def cmd_summary(cfg: Config, db: Database, notifier: Notifier) -> int:
    counts = db.counts()
    actions: list[str] = []
    for row in db.listings_by_status(("manual_action",), limit=20):
        actions.append(f"{row['title']} — {row['employer']} ({row['apply_method']})")
    for app in db.applications_since(hours=48):
        if app.get("status") == "awaiting_approval":
            actions.append(f"Draft #{app['id']} waiting for approval — {app['subject']}")
    stats = {
        "listings_new": counts.get("new", 0),
        "matched": counts.get("matched", 0),
        "queued": counts.get("queued", 0),
        "applied": counts.get("applied", 0),
        "needs_you": counts.get("manual_action", 0),
        "skipped": counts.get("skipped", 0),
        "scam_flagged": counts.get("flagged", 0),
        "expired": counts.get("expired", 0),
    }
    notifier.daily_summary(stats, actions)
    print(json.dumps(stats, indent=2))
    print("\nNeeds your hands:")
    print("\n".join(f"  - {a}" for a in actions) or "  (nothing)")
    return 0


def cmd_pipeline(cfg: Config, db: Database, notifier: Notifier, wait_minutes: int = 0) -> int:
    run_id = db.start_run("full_pipeline")
    log_lines: list[str] = []
    errors: list[str] = []

    def step(name: str, fn: Any) -> int:
        try:
            code = fn(cfg, db, notifier)
            log_lines.append(f"{name}: exit {code}")
            return code
        except Exception as exc:
            message = f"{name} crashed: {type(exc).__name__}: {exc}"
            log.exception(message)
            errors.append(message)
            log_lines.append(message)
            notifier.error(f"Pipeline step failed — {name}", message)
            return 1

    step("scrape", cmd_scrape)
    step("match", cmd_match)
    step("draft", cmd_draft)
    if cfg.approval_mode == "A" and wait_minutes > 0:
        cmd_approvals(cfg, db, notifier, wait_minutes)
    step("send", cmd_send)
    if cfg.token_path.exists():
        step("replies", cmd_replies)
    else:
        log_lines.append("replies: skipped (no Gmail token — run python -m app.gmail_auth)")
    step("summary", cmd_summary)

    db.finish_run(run_id, "error" if errors else "ok", {"errors": len(errors)}, "\n".join(log_lines), "; ".join(errors) or None)
    print("\n".join(log_lines))
    return 1 if errors else 0


def cmd_send_test(cfg: Config, db: Database, notifier: Notifier, to: str | None = None) -> int:
    """Send a clearly marked verification message to the owner's own mailbox."""
    target = to or cfg.gmail_address or "danielmikwala@gmail.com"
    if target.strip().lower() != (cfg.gmail_address or "danielmikwala@gmail.com").strip().lower():
        print("Refusing test send: recipient must be the configured owner mailbox.")
        return 4
    sender = GmailSender(cfg, db, notifier)
    from email.message import EmailMessage
    message = sender.build_mime(
        target,
        "Ntchito Pilot — verification email (test sender)",
        "This is a harmless verification email from Ntchito Pilot.\\n\\n"
        "No CV, certificates or job application details are included.",
        [],
    )
    if cfg.dry_run:
        import datetime as _dt
        outbox = cfg.resolve(str(cfg.get("sending.outbox_dir", "outbox")))
        outbox.mkdir(parents=True, exist_ok=True)
        path = outbox / f"verification-{_dt.datetime.now():%Y%m%d-%H%M%S}.eml"
        path.write_bytes(bytes(message))
        print(f"DRY RUN: wrote {path}")
        return 0
    service = sender._service()
    import base64
    raw = base64.urlsafe_b64encode(bytes(message)).decode()
    result = service.users().messages().send(userId="me", body={"raw": raw}).execute()
    print(f"Test email sent to {target}; Gmail message id: {result.get('id')}")
    return 0


COMMANDS = {
    "status": cmd_status,
    "scrape": cmd_scrape,
    "match": cmd_match,
    "draft": cmd_draft,
    "send": cmd_send,
    "send_test": lambda *a: cmd_send_test(a[0], a[1], a[2]),
    "telegram_test": cmd_telegram_test,
    "replies": cmd_replies,
    "summary": cmd_summary,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jobbot", description="Ntchito Pilot — automated job applications for Malawi")
    parser.add_argument("command", choices=[*COMMANDS, "pipeline", "approvals", "autopilot", "intake"], help="what to run")
    parser.add_argument("--config", default=None, help="path to config.yaml")
    parser.add_argument("--dry-run", action="store_true", help="force dry run for this invocation")
    parser.add_argument("--wait-approvals", type=int, default=0, help="minutes to wait for Telegram taps (pipeline/approvals)")
    parser.add_argument("--intake-seconds", type=int, default=45, help="seconds to poll Telegram in intake mode")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    setup_logging(args.verbose)
    cfg = load_config(args.config)
    if args.dry_run:
        import os

        os.environ["JOBBOT_FORCE_DRY_RUN"] = "1"
    db = Database(cfg.db_path)
    notifier = Notifier(cfg, db)

    try:
        if args.command == "pipeline":
            return cmd_pipeline(cfg, db, notifier, args.wait_approvals or 10)
        if args.command == "autopilot":
            return cmd_autopilot(cfg, db, notifier)
        if args.command == "approvals":
            return cmd_approvals(cfg, db, notifier, args.wait_approvals or 30)
        if args.command == "intake":
            return cmd_intake(cfg, db, notifier, args.intake_seconds)
        return COMMANDS[args.command](cfg, db, notifier)
    except Exception as exc:
        log.exception("fatal: %s", exc)
        notifier.error("Jobbot crashed", f"{type(exc).__name__}: {exc}")
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
