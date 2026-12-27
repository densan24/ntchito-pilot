"""Google Apps Script web-app email transport.

This is the alternative to the Gmail API: a Google Apps Script deployment
(see config.yaml -> sending.channel) that accepts a single JSON POST and
forwards the email. It does NOT support attachments — the worker composes the
letter as text and attaches CVs only when sending through the Gmail path, so
applications via this channel list their attachment names in the audit log and
body. If you need attachments, keep sending through the Gmail API.

The endpoint is YOUR deployment, given by you in .env as GAS_WEB_APP_URL.
It is expected to accept:
    POST  GAS_WEB_APP_URL
    body  {"to": str, "subject": str, "body": str}   (text/plain, UTF-8)
    and return:
        200  {"ok": true, "message_id": "<id>"}     (or a plain string)

A GET to the deployment answers with "doGet not found" simply because the web
app is POST-only.
"""
from __future__ import annotations

import logging
import os
from typing import Any

import requests

from app.config import Config

log = logging.getLogger("jobbot.gas_sender")

DEFAULT_MESSAGE_ID_KEY = "message_id"


class GasSender:
    def __init__(self, cfg: Config):
        self.url = os.getenv("GAS_WEB_APP_URL") or cfg.get("sending.gas_web_app_url")
        if not self.url:
            raise RuntimeError(
                "GAS_WEB_APP_URL is not set in automation/.env — "
                "add your Apps Script web app URL there first"
            )

    def send(self, to: str, subject: str, body: str) -> dict[str, Any]:
        payload = {"to": to, "subject": subject, "body": body}
        response = requests.post(
            self.url,
            json=payload,
            timeout=60,
            headers={"User-Agent": "NtchitoPilot/1.0", "Content-Type": "application/json"},
        )
        response.raise_for_status()
        raw = response.text.strip()
        parsed: Any = raw
        try:
            parsed = response.json()
        except ValueError:
            pass
        ok = False
        message_id = None
        if isinstance(parsed, dict):
            ok = bool(parsed.get("ok", parsed.get("success", False)))
            message_id = parsed.get(DEFAULT_MESSAGE_ID_KEY) or parsed.get("messageId") or parsed.get("message_id")
        elif isinstance(parsed, (str, int)) and parsed:
            ok = True
            message_id = str(parsed)[:120]
        return {
            "ok": ok,
            "message_id": message_id,
            "status_code": response.status_code,
            "reply_preview": (raw[:300] if isinstance(raw, str) else ""),
        }


if __name__ == "__main__":  # stage-test: python -m app.gas_sender
    from app.config import load_config

    cfg = load_config()
    try:
        result = GasSender(cfg).send(
            to="danielmikwala@gmail.com",
            subject="Ntchito Pilot — verification email (test sender)",
            body=(
                "This is a harmless verification email from the GAS web app transport.\n\n"
                "If you did NOT expect it, stop and check automation/.env —\n"
                "the GAS_WEB_APP_URL there is the only place sending is routed."
            ),
        )
    except Exception as exc:
        print("FAILED:", exc)
        raise SystemExit(1)
    print("ok:", result.get("ok"), "| status:", result.get("status_code"))
    print("message_id:", result.get("message_id"))
    print("reply_preview:", result.get("reply_preview"))
