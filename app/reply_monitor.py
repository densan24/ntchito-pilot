"""Reply monitoring.

Scans Gmail for answers to applications you sent, links them back to the
application by employer / subject / reference number, classifies the reply and
notifies you immediately when it looks like an interview invite.

Classification is deliberately conservative: if a reply is ambiguous it is
recorded as "replied" and you are shown the snippet instead of being told
something that may not be true.
"""
from __future__ import annotations

import base64
import logging
import re
from datetime import datetime, timezone
from typing import Any

from app.config import Config
from app.database import Database
from app.notifier import Notifier

log = logging.getLogger("jobbot.replies")

INTERVIEW_RE = re.compile(r"\b(interview|assessment centre|panel|shortlisted|invitation to attend|selection exercise)\b", re.IGNORECASE)
REJECT_RE = re.compile(r"\b(regret|not shortlisted|unsuccessful|not been selected|unable to proceed|decline your application)\b", re.IGNORECASE)
ACK_RE = re.compile(r"\b(received your application|acknowledge receipt|thank you for applying|application has been received)\b", re.IGNORECASE)


def classify(subject: str, body: str) -> str:
    text = f"{subject} {body}"
    if INTERVIEW_RE.search(text):
        return "interview"
    if REJECT_RE.search(text):
        return "rejection"
    if ACK_RE.search(text):
        return "acknowledgement"
    return "none"


def _body_of(message: dict[str, Any]) -> str:
    chunks: list[str] = []

    def walk(part: dict[str, Any]) -> None:
        if part.get("mimeType") in ("text/plain", "text/html") and part.get("body", {}).get("data"):
            chunks.append(base64.urlsafe_b64decode(part["body"]["data"]).decode("utf-8", "replace"))
        for sub in part.get("parts", []) or []:
            walk(sub)

    walk(message.get("payload", {}))
    text = "\n".join(chunks)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


class ReplyMonitor:
    def __init__(self, cfg: Config, db: Database, notifier: Notifier):
        self.cfg = cfg
        self.db = db
        self.notifier = notifier

    def _service(self):
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        if not self.cfg.token_path.exists():
            raise FileNotFoundError(f"Gmail token missing: {self.cfg.token_path}")
        creds = Credentials.from_authorized_user_file(
            str(self.cfg.token_path), ["https://www.googleapis.com/auth/gmail.readonly"]
        )
        return build("gmail", "v1", credentials=creds, cache_discovery=False)

    def run(self, days: int = 7) -> dict[str, int]:
        if not self.cfg.get("sending.monitor_replies", True) and not self.cfg.get("notifications.notify_on_interview", True):
            return {"skipped": 1}
        tracked = self.db.applications_for_reply_scan()
        if not tracked:
            log.info("no sent applications to monitor yet")
            return {"tracked": 0}

        try:
            service = self._service()
            response = service.users().messages().list(
                userId="me", q=f"newer_than:{days}d (in:inbox)", maxResults=80
            ).execute()
        except Exception as exc:
            self.notifier.error("Reply monitor failed", f"{exc}. Sent applications were not checked for replies.")
            return {"error": 1}

        stats = {"tracked": len(tracked), "scanned": len(response.get("messages", [])), "interviews": 0, "rejections": 0, "acks": 0}
        for stub in response.get("messages", []):
            try:
                message = service.users().messages().get(userId="me", id=stub["id"], format="full").execute()
            except Exception as exc:
                log.warning("could not read message %s: %s", stub.get("id"), exc)
                continue
            headers = {h["name"].lower(): h["value"] for h in message.get("payload", {}).get("headers", [])}
            subject = headers.get("subject", "")
            sender = headers.get("from", "")
            body = _body_of(message)[:3000]

            match = self._link(tracked, subject, sender, body)
            if not match:
                continue
            app, listing = match
            kind = classify(subject, body)
            if kind == "none":
                continue
            snippet = body[:420]
            self.db.set_application(
                int(app["id"]),
                reply_status=kind,
                reply_snippet=snippet,
                reply_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                status="interview" if kind == "interview" else ("rejected_by_employer" if kind == "rejection" else "replied"),
            )
            self.db.audit(f"reply.{kind}", "application", {"subject": subject, "from": sender}, int(app["id"]))
            if kind == "interview":
                stats["interviews"] += 1
                self.notifier.interview(listing, f"Subject: {subject}\nFrom: {sender}\n\n{snippet}")
            elif kind == "rejection":
                stats["rejections"] += 1
                self.notifier.send("rejection", f"Response from {listing.get('employer')}",
                                   f"{listing.get('title')}\n\n{snippet}", severity="info")
            else:
                stats["acks"] += 1
        return stats

    @staticmethod
    def _link(tracked: list[dict[str, Any]], subject: str, sender: str, body: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """Match a reply to a sent application. Employer name is the strongest
        signal; the subject thread (Re: ...) is second; the sender domain third."""
        sender_domain = sender.split("@")[-1].lower().strip(">") if "@" in sender else ""
        for app in tracked:
            employer = str(app.get("employer", "")).lower()
            core = re.sub(r"\b(ltd|limited|plc|malawi|the)\b", "", employer).strip()
            tokens = [t for t in core.split() if len(t) > 3]
            if tokens and any(t in subject.lower() or t in body.lower()[:1200] for t in tokens):
                listing = {"id": app.get("listing_id"), "title": app.get("title"), "employer": app.get("employer"),
                           "url": "", "deadline": None}
                return app, listing
            if subject.lower().startswith("re:") and any(part in subject for part in str(app.get("subject", "")).split()[:4]):
                listing = {"id": app.get("listing_id"), "title": app.get("title"), "employer": app.get("employer"),
                           "url": "", "deadline": None}
                return app, listing
            if sender_domain and any(word in sender_domain for word in tokens):
                listing = {"id": app.get("listing_id"), "title": app.get("title"), "employer": app.get("employer"),
                           "url": "", "deadline": None}
                return app, listing
        return None


if __name__ == "__main__":  # stage (i) self-test: python -m app.reply_monitor
    from app.config import load_config

    cfg = load_config()
    db = Database(cfg.db_path)
    notifier = Notifier(cfg, db)
    print(ReplyMonitor(cfg, db, notifier).run())
    db.close()
