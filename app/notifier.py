"""Telegram notifier + one-tap approval handling.

If TELEGRAM_BOT_TOKEN is missing the notifier degrades gracefully: everything is
written to the local `notifications` table in SQLite and printed to the log, so
you never lose a message silently.
"""
from __future__ import annotations

import logging
import re
import time
import html
from typing import Any, Callable
from urllib.parse import quote

import requests

from app.config import Config
from app.database import Database

log = logging.getLogger("jobbot.notifier")

API = "https://api.telegram.org/bot{token}/{method}"


class Notifier:
    def __init__(self, cfg: Config, db: Database):
        self.cfg = cfg
        self.db = db
        self.token = cfg.telegram_token
        self.chat_id = cfg.telegram_chat_id
        self.enabled = bool(self.token and self.chat_id and cfg.get("notifications.telegram", True))
        self._auth_failed = False
        self._poll_failures = 0
        self._last_error = ""
        if not self.enabled:
            log.warning("Telegram not configured — notifications will be stored locally only")

    def _safe_error(self, text: str) -> str:
        """Never write the secret bot token into logs."""
        return text.replace(self.token, "<token redacted>") if self.token else text

    def health_check(self) -> dict[str, Any]:
        """Return Telegram bot identity without exposing its token."""
        result = self._call("getMe", {})
        self._auth_failed = not bool(result and result.get("ok"))
        if not result or not result.get("ok"):
            return {"ok": False, "detail": "Telegram getMe failed; check bot token"}
        user = result.get("result", {})
        return {"ok": True, "username": user.get("username"), "first_name": user.get("first_name")}

    # ------------------------------------------------------------------ core
    def _call(self, method: str, payload: dict[str, Any], timeout: int = 20, attempts: int = 3) -> dict[str, Any] | None:
        if not self.enabled or (self._auth_failed and method != "getMe"):
            return None
        url = API.format(token=self.token, method=method)
        for attempt in range(attempts):
            try:
                res = requests.post(url, json=payload, timeout=timeout)
                if res.status_code == 409:
                    log.warning("Telegram %s conflict (another poller is using this bot); backing off", method)
                    return None
                if res.status_code in (401, 403):
                    self._auth_failed = True
                    log.error("Telegram rejected the bot token (HTTP %s); check TELEGRAM_BOT_TOKEN in .env", res.status_code)
                    return None
                if res.status_code == 429:
                    retry_after = min(10, int(res.json().get("parameters", {}).get("retry_after", 5)))
                    log.warning("Telegram 429 — sleeping %ss", retry_after)
                    time.sleep(retry_after)
                    continue
                if res.status_code >= 400:
                    self._last_error = self._safe_error(res.text[:400])
                    log.warning("Telegram %s returned HTTP %s: %s", method, res.status_code,
                                self._safe_error(res.text[:180]))
                    return None
                self._last_error = ""
                return res.json()
            except requests.RequestException as exc:
                detail = self._safe_error(str(exc))
                self._last_error = detail
                if attempt + 1 < attempts:
                    log.debug("Telegram %s failed (attempt %d): %s", method, attempt + 1, detail)
                else:
                    log.warning("Telegram %s failed after %d attempt(s): %s", method, attempts, detail)
                time.sleep(min(2 ** attempt, 4))
        return None

    def send(self, kind: str, title: str, body: str, severity: str = "info",
             action_url: str | None = None, action_label: str | None = None,
             buttons: list[list[dict[str, str]]] | None = None) -> bool:
        icon = {"error": "🔴", "warning": "🟠", "action": "🟡", "success": "🟢"}.get(severity, "🔵")
        safe_title = html.escape(str(title), quote=False)
        text = f"{icon} <b>{safe_title}</b>\n\n{body}"
        if action_url and action_label:
            text += f'\n\n<a href="{html.escape(str(action_url), quote=True)}">{html.escape(str(action_label), quote=False)}</a>'
        text += f"\n\n<i>{time.strftime('%a %H:%M')} Malawi time</i>"

        payload: dict[str, Any] = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        result = self._call("sendMessage", payload, timeout=12, attempts=2)
        if not (result and result.get("ok")) and "can't parse entities" in self._last_error.lower():
            # Raw email snippets often contain <address@example.com>, which Telegram
            # treats as an invalid HTML tag. Fall back to safe plain text so the
            # alert is never lost.
            stripped = re.sub(r"</?(?:b|i|pre|a)(?:\s[^>]*)?>", "", str(body))
            plain = f"{icon} {safe_title}\n\n{html.escape(stripped, quote=False)}"
            if action_url and action_label:
                plain += f"\n\n{action_label}: {action_url}"
            plain += f"\n\n{time.strftime('%a %H:%M')} Malawi time"
            fallback = {"chat_id": self.chat_id, "text": plain, "disable_web_page_preview": True}
            if buttons:
                fallback["reply_markup"] = {"inline_keyboard": buttons}
            result = self._call("sendMessage", fallback, timeout=12, attempts=1)
        delivered = bool(result and result.get("ok"))
        self.db.add_notification(kind=kind, title=title, body=body, severity=severity,
                                 action_url=action_url, delivered=delivered)
        if not delivered:
            log.info("[telegram not delivered] %s: %s", title, body.replace("\n", " ")[:300])
        return delivered

    # ------------------------------------------------------------- shortcuts
    def error(self, title: str, body: str) -> bool:
        if not self.cfg.get("notifications.notify_on_error", True):
            return False
        return self.send("error", title, body, severity="error")

    def daily_summary(self, stats: dict[str, Any], actions_needed: list[str]) -> bool:
        lines = [f"• {k}: {v}" for k, v in stats.items()]
        body = "Today's pipeline:\n" + "\n".join(lines)
        if actions_needed:
            body += "\n\nNeeds your hands:\n" + "\n".join(f"→ {a}" for a in actions_needed[:8])
        return self.send("daily_summary", "Daily summary", body, severity="info")

    def whatsapp_job(self, listing: dict[str, Any], message: str) -> bool:
        number = str(listing.get("apply_target") or "").replace("+", "")
        link = f"https://wa.me/{number}?text={quote(message)}" if number else None
        body = (
            f"{listing.get('title')} — {listing.get('employer')}\n"
            f"Deadline: {listing.get('deadline') or 'not published'}\n"
            f"Location: {listing.get('location')}\n\n"
            f"Ready-to-send message:\n<i>{message}</i>\n\n"
            "Nothing was sent for you. Tap the link, check the message, press send."
        )
        return self.send("whatsapp_job", "WhatsApp application needed", body, severity="action",
                         action_url=link, action_label="📱 Open WhatsApp with the message prefilled")

    def form_job(self, listing: dict[str, Any], summary: str) -> bool:
        return self.send(
            "manual_job",
            f"Portal/form application — {listing.get('title')}",
            f"{listing.get('employer')} | {listing.get('location')} | score {listing.get('score')}\n"
            f"Deadline: {listing.get('deadline') or 'not published'}\n\n{summary}\n\n"
            "The system does not auto-fill forms or portals.",
            severity="action",
            action_url=str(listing.get("apply_target") or listing.get("url")),
            action_label="🔗 Open the application page",
        )

    def interview(self, listing: dict[str, Any], snippet: str) -> bool:
        return self.send("interview", f"INTERVIEW INVITE — {listing.get('employer')}",
                         f"{html.escape(str(listing.get('title')), quote=False)}\n\n{html.escape(str(snippet), quote=False)}",
                         severity="success",
                         action_url=str(listing.get("url")), action_label="Open the listing")

    def approval_request(self, application_id: int, listing: dict[str, Any], letter: Any) -> bool:
        email_preview = html.escape(str(letter.body)[:1200])
        cover_preview = html.escape(str(getattr(letter, "cover_letter_body", ""))[:900])
        cover_name = str(getattr(letter, "cover_letter_pdf", "")).split("/")[-1]
        body = (
            f"<b>{html.escape(str(listing.get('title') or 'Job vacancy'))}</b> — {html.escape(str(listing.get('employer') or 'Unknown employer'))}\n"
            f"Score: {html.escape(str(listing.get('score') or 'n/a'))} | Deadline: {html.escape(str(listing.get('deadline') or 'not published'))}\n"
            f"To: {html.escape(str(listing.get('apply_target') or 'not available'))}\n"
            f"Subject: {html.escape(str(letter.subject))}\n"
            f"Email: {len(str(letter.body).split())} words / {len([p for p in str(letter.body).split(chr(10)+chr(10)) if p.strip()])} paragraphs\n"
            f"Attachments: {len(letter.attachments)} ({html.escape(', '.join(p.split('/')[-1] for p in letter.attachments))})\n"
            f"Cover letter PDF: {html.escape(cover_name or 'not required by advert')}\n\n"
            f"<b>EMAIL MESSAGE</b>\n<pre>{email_preview}</pre>\n"
            + (f"<b>COVER LETTER PREVIEW</b>\n<pre>{cover_preview}</pre>" if cover_preview else "")
        )
        buttons = [[
            {"text": "✅ Approve & send", "callback_data": f"approve:{application_id}"},
            {"text": "❌ Reject", "callback_data": f"reject:{application_id}"},
        ]]
        return self.send("approval", f"Draft #{application_id} needs approval", body, severity="action", buttons=buttons)

    # --------------------------------------------------------- button polling
    def poll_approvals(
        self,
        timeout_seconds: int = 600,
        on_decision: Callable[[str, int], None] | None = None,
        on_message: Callable[..., None] | None = None,
    ) -> list[tuple[str, int]]:
        """Long-poll getUpdates for inline button presses and pasted job adverts.

        KISS choice: polling instead of a webhook, because a webhook needs a
        public HTTPS endpoint and a running server. GitHub Actions runs this for
        `--wait-approvals` minutes after drafting; anything undecided stays in
        the queue and is re-sent as a reminder on the next run.
        """
        if not self.enabled:
            return []
        decisions: list[tuple[str, int]] = []
        handled_message = False
        deadline = time.time() + timeout_seconds
        offset = int(self.db.get_state("telegram_offset", "0"))
        while time.time() < deadline:
            # Short long-poll with a single attempt: a flaky link must not turn
            # into 3 x 35s retries and hundreds of warning lines per hour.
            data = self._call(
                "getUpdates",
                {"offset": offset, "timeout": 10, "allowed_updates": ["callback_query", "message"]},
                timeout=18,
                attempts=1,
            )
            if not data:
                if self._auth_failed:
                    break
                self._poll_failures += 1
                if self._poll_failures == 1:
                    log.warning("Telegram approval polling unreachable; retrying with backoff")
                time.sleep(min(5 + 5 * self._poll_failures, 25))
                continue
            if self._poll_failures:
                log.info("Telegram approval polling recovered after %d failed attempt(s)", self._poll_failures)
            self._poll_failures = 0
            for update in data.get("result", []):
                offset = max(offset, int(update.get("update_id", 0)) + 1)
                message = update.get("message")
                if message and on_message is not None:
                    handled_message = True
                    photo = message.get("photo") or []
                    doc = message.get("document") or {}
                    file_id = str((photo[-1] if photo else doc).get("file_id") or "")
                    if not photo and not str(doc.get("mime_type") or "").startswith("image/"):
                        file_id = ""  # non-image documents are not adverts
                    try:
                        on_message(
                            text=str(message.get("text") or ""),
                            caption=str(message.get("caption") or ""),
                            photo_file_id=file_id,
                            sender_id=str((message.get("from") or {}).get("id") or ""),
                        )
                    except Exception as exc:
                        log.exception("Telegram advert intake failed")
                        self.error("Telegram advert intake failed", f"{type(exc).__name__}: {exc}")
                query = update.get("callback_query")
                if not query:
                    continue
                payload = str(query.get("data", ""))
                sender_id = str((query.get("from") or {}).get("id", ""))
                if sender_id != str(self.cfg.telegram_approver_id or ""):
                    self._call("answerCallbackQuery", {
                        "callback_query_id": query.get("id"),
                        "text": "You are not authorised to approve this application."
                    })
                    continue
                self._call("answerCallbackQuery", {"callback_query_id": query.get("id"), "text": "Decision received"})
                if ":" in payload:
                    action, raw_app_id = payload.split(":", 1)
                    try:
                        app_id = int(raw_app_id)
                    except ValueError:
                        continue
                    if action in ("approve", "reject"):
                        decisions.append((action, app_id))
                        self._call("sendMessage", {"chat_id": self.chat_id, "text": f"Recorded: {action} #{app_id}"})
                        if on_decision:
                            on_decision(action, app_id)
            self.db.set_state("telegram_offset", str(offset))
            if decisions or handled_message:
                break
        self.db.set_state("telegram_offset", str(offset))
        return decisions
