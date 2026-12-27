"""One-off Gmail OAuth flow.

Run this on your own computer, ONCE:

    python -m app.gmail_auth

A browser window opens, you sign in with the Gmail account you apply from, click
Allow, and credentials/token.json is written. That token is refreshed
automatically afterwards. Your password is never asked for and never stored.

Scopes requested (the minimum that works):
  gmail.readonly  -> read LinkedIn alert emails and monitor replies
  gmail.send      -> send application emails as you
"""
from __future__ import annotations

import os
from pathlib import Path

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
]


def token_health(cfg) -> tuple[str, str]:
    """Check (and if possible refresh) the stored OAuth token.

    Returns ("ok" | "missing" | "invalid", human-readable detail). Testing-mode
    Google OAuth refresh tokens expire after 7 days, so this detects the exact
    condition that otherwise produces `invalid_grant` on every scrape/reply run.
    """
    if not cfg.token_path.exists():
        return "missing", "No Gmail OAuth token — run: python -m app.gmail_auth"
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials

        creds = Credentials.from_authorized_user_file(str(cfg.token_path), SCOPES)
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            cfg.token_path.write_text(creds.to_json(), encoding="utf-8")
            try:
                os.chmod(cfg.token_path, 0o600)
            except OSError:
                pass
        if not creds.valid:
            return "invalid", "Gmail OAuth token expired or revoked — run: python -m app.gmail_auth"
        return "ok", "Gmail OAuth token valid"
    except Exception as exc:
        detail = str(exc)
        if "invalid_grant" in detail:
            return "invalid", "Gmail OAuth refresh token expired/revoked — run: python -m app.gmail_auth"
        return "invalid", f"Gmail OAuth token unusable ({type(exc).__name__}) — run: python -m app.gmail_auth"


def main() -> None:
    from app.config import load_config

    cfg = load_config()
    cfg.credentials_dir.mkdir(parents=True, exist_ok=True)
    secret: Path = cfg.client_secret_path

    if not secret.exists():
        print("=" * 72)
        print("STEP 1 is missing:", secret)
        print("""
How to get it (plain language, about 10 minutes):
 1. Go to https://console.cloud.google.com and sign in with the SAME Gmail you
    apply from (danielmikwala@gmail.com).
 2. Create a project, e.g. "ntchito-pilot".
 3. Left menu -> "APIs & Services" -> "Library" -> search "Gmail API" -> Enable.
 4. "APIs & Services" -> "OAuth consent screen":
      User type: External. Fill app name, your email in both email boxes,
      add your own Gmail under "Audience -> Test users" (this is the step
      people forget, and it is why login fails), then Save.
 5. "APIs & Services" -> "Credentials" -> "+ CREATE CREDENTIALS" ->
      "OAuth client ID" -> Application type "Desktop app" -> Create.
 6. Click "Download JSON", rename the file to client_secret.json and put it in:
      """ + str(cfg.credentials_dir) + """
 7. Run this command again.
""")
        print("=" * 72)
        return

    from google_auth_oauthlib.flow import InstalledAppFlow

    os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"  # allows the localhost redirect
    flow = InstalledAppFlow.from_client_secrets_file(str(secret), SCOPES)
    # --console works on a headless VM (no browser): prints a URL, you paste back the code.
    if "--console" in os.sys.argv or os.environ.get("JOBBOT_GMAIL_AUTH_CONSOLE") == "1":
        creds = flow.run_console()
    else:
        try:
            creds = flow.run_local_server(port=0, prompt="consent")
        except Exception:
            print("Browser flow failed. Re-run with --console for a headless/VM-friendly flow.")
            raise

    from googleapiclient.discovery import build
    service = build("gmail", "v1", credentials=creds, cache_discovery=False)
    actual = str(service.users().getProfile(userId="me").execute().get("emailAddress", "")).strip().lower()
    expected = (cfg.gmail_address or "danielmikwala@gmail.com").strip().lower()
    if actual != expected:
        raise RuntimeError(
            f"You authenticated as {actual or 'an unknown account'}, but this project is configured for {expected}. "
            "No token was saved. Sign in with the correct Gmail account and retry."
        )

    cfg.token_path.write_text(creds.to_json(), encoding="utf-8")
    try:
        os.chmod(cfg.token_path, 0o600)
    except OSError:
        pass
    print(f"Token written to {cfg.token_path}")
    print("You can close the browser. Test it with:  python -m app.reply_monitor")


if __name__ == "__main__":
    main()
