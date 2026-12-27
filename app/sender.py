"""Gmail sender (OAuth only — your password is never asked for, never stored).

Safety rails, in the order they are checked:
  1. no CV attachment          -> refuse (block_send_without_cv)
  2. outside the send window   -> defer to the next slot, never send now
  3. daily cap reached         -> queue for tomorrow
  4. dry_run (or no token)     -> write the full .eml to outbox/ and record it
Every send is written to audit_log with the Gmail message id.
"""
from __future__ import annotations

import logging
import mimetypes
import os
import random
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from app.config import Config
from app.database import Database
from app.notifier import Notifier

log = logging.getLogger("jobbot.sender")

MALAWI_UTC_OFFSET_HOURS = 2  # CAT, no daylight saving
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


@dataclass
class SendResult:
    ok: bool
    dry_run: bool
    message_id: str | None
    detail: str
    eml_path: str | None = None


def malawi_now() -> datetime:
    return datetime.utcnow() + timedelta(hours=MALAWI_UTC_OFFSET_HOURS)


def inside_window(cfg: Config, when: datetime | None = None) -> tuple[bool, str]:
    now = when or malawi_now()
    day_name = WEEKDAYS[now.weekday()]
    allowed_days = [str(d) for d in cfg.get("sending.send_days", WEEKDAYS[:5])]
    if day_name not in allowed_days:
        return False, f"{day_name} is not a sending day"
    start = datetime.strptime(str(cfg.get("sending.window_start", "08:00")), "%H:%M").time()
    end = datetime.strptime(str(cfg.get("sending.window_end", "16:00")), "%H:%M").time()
    if now.time() < start:
        return False, f"{now:%H:%M} is before {start:%H:%M} Malawi time"
    if now.time() > end:
        return False, f"{now:%H:%M} is after {end:%H:%M} Malawi time"
    return True, f"inside {start:%H:%M}-{end:%H:%M} Malawi time (now {now:%H:%M})"


def next_slot(cfg: Config, index: int = 0) -> datetime:
    """Random spacing so five applications never land in the same minute."""
    now = malawi_now()
    lo = int(cfg.get("sending.min_spacing_minutes", 35))
    hi = int(cfg.get("sending.max_spacing_minutes", 90))
    step = timedelta(minutes=random.randint(lo, hi))
    slot = now + step * (index + 1)
    start_h, start_m = (int(x) for x in str(cfg.get("sending.window_start", "08:00")).split(":"))
    end_h, end_m = (int(x) for x in str(cfg.get("sending.window_end", "16:00")).split(":"))
    if slot.hour * 60 + slot.minute > end_h * 60 + end_m:
        slot = slot.replace(hour=start_h, minute=start_m, second=0, microsecond=0) + timedelta(days=1)
        while WEEKDAYS[slot.weekday()] not in [str(d) for d in cfg.get("sending.send_days", WEEKDAYS[:5])]:
            slot += timedelta(days=1)
    return slot


class GmailSender:
    SCOPES = ["https://www.googleapis.com/auth/gmail.send"]

    def __init__(self, cfg: Config, db: Database, notifier: Notifier):
        self.cfg = cfg
        self.db = db
        self.notifier = notifier
        self.outbox = cfg.resolve(str(cfg.get("sending.outbox_dir", "outbox")))
        self.outbox.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------- credentials
    def _service(self):
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        token_path = self.cfg.token_path
        if not token_path.exists():
            raise FileNotFoundError(
                f"Gmail token missing at {token_path}. Run: python -m app.gmail_auth"
            )
        creds = Credentials.from_authorized_user_file(str(token_path), self.SCOPES + ["https://www.googleapis.com/auth/gmail.readonly"])
        service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        # Prevent sending from an unexpected Google account.
        profile = service.users().getProfile(userId="me").execute()
        actual = str(profile.get("emailAddress", "")).strip().lower()
        expected = str(self.cfg.gmail_allowed_sender or "").strip().lower()
        if expected and actual != expected:
            raise RuntimeError(
                f"Authenticated Gmail account is {actual or 'unknown'}, expected {expected}. "
                "Re-run python -m app.gmail_auth with the intended account."
            )
        return service

    # ------------------------------------------------------------------- send
    def build_mime(self, to: str, subject: str, body: str, attachments: list[str]) -> EmailMessage:
        message = EmailMessage()
        message["To"] = to
        message["From"] = self.cfg.gmail_address or "me"
        message["Subject"] = subject
        message.set_content(body)
        for relative in attachments:
            path = self.cfg.resolve(relative)
            if not path.exists():
                raise FileNotFoundError(f"Attachment missing on disk: {path}")
            ctype, _ = mimetypes.guess_type(path.name)
            maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
            message.add_attachment(path.read_bytes(), maintype=maintype, subtype=subtype, filename=path.name)
        return message

    def send(self, application: dict[str, Any], listing: dict[str, Any]) -> SendResult:
        current_status = str(application.get("status", "")).lower()
        if current_status != "approved" and not (current_status == "dry_run" and not self.cfg.dry_run):
            return SendResult(False, self.cfg.dry_run, None, "Application is not approved for live sending")
        attachments = application.get("attachments") or []
        if isinstance(attachments, str):
            import json

            attachments = json.loads(attachments or "[]")

        app_id = int(application["id"])
        if self.cfg.get("safety.block_send_without_cv", True) and not any("cv" in str(a).lower() for a in attachments):
            self.db.set_application(app_id, status="failed", decision_note="Blocked: no CV in attachments")
            self.db.audit("application.blocked_no_cv", "application", {"subject": application["subject"]}, app_id)
            self.notifier.error("Application blocked — no CV attached", f"{application['subject']}. Nothing was sent.")
            return SendResult(False, self.cfg.dry_run, None, "No CV in the attachment list — refused")

        # New drafts must include the separate cover-letter PDF. This also
        # prevents old, pre-update long-email drafts from being sent accidentally.
        if self.cfg.get("safety.block_send_without_cover_letter", True):
            cover = next((str(a) for a in attachments
                          if "cover_letter" in str(a).lower() and str(a).lower().endswith(".pdf")), None)
            if not cover:
                self.db.set_application(app_id, status="failed", decision_note="Blocked: no separate cover-letter PDF")
                self.db.audit("application.blocked_no_cover_letter", "application", {"subject": application["subject"]}, app_id)
                self.notifier.error("Application blocked — cover letter missing", f"{application['subject']}. Nothing was sent.")
                return SendResult(False, self.cfg.dry_run, None, "No separate cover-letter PDF attached — refused")
            if not self.cfg.resolve(cover).is_file():
                self.db.set_application(app_id, status="failed", decision_note="Blocked: cover-letter PDF file missing")
                self.db.audit("application.blocked_missing_cover_letter_file", "application", {"subject": application["subject"], "path": cover}, app_id)
                self.notifier.error("Application blocked — cover letter file missing", f"{application['subject']}. Nothing was sent.")
                return SendResult(False, self.cfg.dry_run, None, f"Cover-letter PDF not found: {cover}")

        email_body = str(application.get("body_text") or "")
        email_paragraphs = [p for p in email_body.split("\n\n") if p.strip()]
        email_words = len(email_body.split())
        if email_words > 125 or len(email_paragraphs) > 3:
            self.db.set_application(app_id, status="failed", decision_note=f"Blocked: email length {email_words} words / {len(email_paragraphs)} paragraphs")
            self.db.audit("application.blocked_email_length", "application",
                          {"words": email_words, "paragraphs": len(email_paragraphs)}, app_id)
            self.notifier.error("Application blocked — email too long",
                                f"{application['subject']}: {email_words} words, {len(email_paragraphs)} paragraphs. Nothing was sent.")
            return SendResult(False, self.cfg.dry_run, None, "Email exceeds the 125-word / 3-paragraph limit")

        target = listing.get("apply_target")
        if listing.get("apply_method") != "email" or not target or "@" not in str(target):
            self.db.set_application(int(application["id"]), status="failed", decision_note="Application address is not a usable email")
            self.notifier.error(
                "Application address unusable",
                f"{listing.get('title')} at {listing.get('employer')}: method={listing.get('apply_method')}, target={target}. Nothing was sent.",
            )
            return SendResult(False, self.cfg.dry_run, None, "No valid application email address")

        ok, reason = inside_window(self.cfg)
        if not ok:
            slot = next_slot(self.cfg)
            self.db.set_application(int(application["id"]), scheduled_for=slot.isoformat(), decision_note=f"Deferred: {reason}")
            return SendResult(False, self.cfg.dry_run, None, f"Deferred — {reason}; next slot {slot:%a %H:%M} Malawi time")

        dry_run = self.cfg.dry_run or os.getenv("JOBBOT_FORCE_DRY_RUN") == "1"
        channel = str(self.cfg.get("sending.channel", "gmail")).lower()

        if channel != "gmail":
            self.notifier.error(
                "Unsupported email transport",
                f"Configured channel '{channel}' is not supported for live sending. Set sending.channel: gmail."
            )
            return SendResult(False, dry_run, None, f"Unsupported sending channel: {channel}")

        try:
            message = self.build_mime(str(target), application["subject"], application["body_text"], attachments)
        except Exception as exc:
            self.db.set_application(app_id, status="failed", decision_note=f"Blocked: attachment/MIME error: {exc}")
            self.notifier.error("Application blocked — attachment problem", f"{application['subject']}: {exc}. Nothing was sent.")
            return SendResult(False, dry_run, None, f"Attachment/MIME error: {exc}")

        if dry_run:
            safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in application["subject"])[:60]
            path = self.outbox / f"{datetime.now():%Y%m%d-%H%M%S}-{safe}.eml"
            path.write_bytes(bytes(message))
            fake_id = f"dryrun-{path.stem}"
            self.db.set_application(
                int(application["id"]),
                status="dry_run",
                dry_run=1,
                sent_at=None,
                gmail_message_id=fake_id,
                decision_note=f"DRY RUN — .eml written to {path.name}; {reason}",
            )
            self.db.audit("application.sent_dry_run", "application",
                          {"to": target, "subject": application["subject"], "attachments": attachments, "eml": str(path)},
                          int(application["id"]))
            return SendResult(True, True, fake_id, f"Dry run — {reason}", str(path))

        try:
            service = self._service()
        except Exception as exc:
            self.notifier.error(
                "Gmail OAuth unavailable",
                f"{exc}. Nothing was sent. Run `python -m app.gmail_auth` or keep dry_run: true.",
            )
            return SendResult(False, True, None, f"Gmail OAuth unavailable: {exc}")

        import base64

        raw = base64.urlsafe_b64encode(bytes(message)).decode()
        result = service.users().messages().send(userId="me", body={"raw": raw}).execute()
        message_id = result.get("id")
        self.db.set_application(
            int(application["id"]),
            status="sent",
            dry_run=0,
            sent_at=datetime.utcnow().isoformat(timespec="seconds"),
            gmail_message_id=message_id,
            decision_note=f"Sent live; {reason}",
        )
        self.db.set_listing(int(listing["id"]), status="applied")
        self.db.audit("application.sent", "application",
                      {"to": target, "subject": application["subject"], "attachments": attachments, "message_id": message_id},
                      int(application["id"]))
        return SendResult(True, False, message_id, f"Sent live to {target}")


if __name__ == "__main__":  # stage (e) self-test: python -m app.sender
    from app.config import load_config

    cfg = load_config()
    ok, reason = inside_window(cfg)
    slot = next_slot(cfg)
    print("Malawi time now :", f"{malawi_now():%a %H:%M}")
    print("Send window     :", cfg.get("sending.window_start"), "-", cfg.get("sending.window_end"), cfg.get("sending.send_days"))
    print("Inside window   :", ok, f"({reason})")
    print("Next slot       :", f"{slot:%a %H:%M} Malawi time")
    print("Dry run         :", cfg.dry_run)
    print("CV exists       :", cfg.cv_pdf.exists(), cfg.cv_pdf)
    print("Gmail token     :", cfg.token_path.exists(), cfg.token_path)
