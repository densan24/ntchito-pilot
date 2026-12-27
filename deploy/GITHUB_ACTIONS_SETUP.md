# Ntchito Pilot on GitHub Actions (5-minute Telegram checks, no card, no PC)

Free, no payment, no billing address, PC stays off. Your GitHub account is enough.
The code lives in a **Public** repo (unlimited free Actions minutes); **your CV, ID, certificates, profile and sent-history snapshot live in a separate Private repo** that the workflow downloads at runtime with a token. Nothing personal is ever public.

**What you get**
- Telegram check every **5 minutes** -> handles job links, pasted text, screenshots sent to `@densanjobsbot`, plus your `/status`, `/sent`, `/replies`, `/pending`, `/start`, `/help` commands.
- Job scrapes 3x/weekdays (08:00, 12:00, 16:00 Malawi time) -> drafts -> **auto-sends any job scoring 65+** (mode B, threshold 65) without waiting for a tap.
- Approval mode B: no external AI, no quota; clean titles, listing-driven attachments, Times New Roman 12pt / 1.5 spacing cover letters only when the advert asks for one.
- Previously sent applications from your PC are seeded into the Actions database so you don't get duplicates.

**Realistic delay:** GitHub schedules can run 5–15 minutes after you send a message (sometimes a bit longer when GitHub is busy). Press **Run workflow** in the Actions tab for an immediate check. This is not instant, but it is close and costs nothing.

---

## Repositories already created and populated
- Public code: `densan24/ntchito-pilot`
- Private documents: `densan24/ntchito-pilot-private`

## Token and secrets already configured
- Fine-grained token `ntchito-docs-actions`: **Contents: Read-only** on `ntchito-pilot-private` only, no expiration, stored as secret `DOCS_REPO_TOKEN`.
- Secrets in `ntchito-pilot`: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `TELEGRAM_APPROVER_ID`, `GMAIL_CLIENT_SECRET`, `GMAIL_TOKEN`, `DOCS_REPO_TOKEN`.
- Variables in `ntchito-pilot`: `PRIVATE_DOCS_REPO=densan24/ntchito-pilot-private`, `JOBBOT_FORCE_DRY_RUN=0`, `GMAIL_ADDRESS=danielmikwala@gmail.com`.

**Never paste secrets into chat or commit them to a repo.**

## Test / use it
- **Actions** tab -> select **telegram-intake** -> **Run workflow** -> **Run workflow**. Wait ~1 minute, check the green tick.
- Send a test job advert (text, link or screenshot) to `@densanjobsbot`. Within ~5–15 minutes (or press **Run workflow** again immediately) it drafts and auto-sends if the score is 65+, or sends a Telegram draft card you can approve/reject.
- Check **jobbot** workflow too (scrapes 3x/day, or Run workflow manually).

## Step 7: Stop the PC autopilot
Close/stop `AUTOPILOT.bat` on your PC so only GitHub polls Telegram. Two pollers on the same bot token will fight over updates.

---

## Good to know
- **Gmail OAuth token (Testing mode) lasts 7 days.** When it expires, run `python -m app.gmail_auth` on your PC and replace the `GMAIL_TOKEN` secret with the new `credentials/token.json` text. Telegram gets an error alert when this happens.
- **Free minutes:** public repos have unlimited free Actions minutes. The 5-minute intake + 3 weekday pipeline runs fit easily.
- **State:** `data/jobbot.db` is restored from the Actions cache each run and saved back, so dedupe and sent history persist. `private_docs/data/known_sent.json` re-seeds the PC's already-sent applications whenever a run starts from an older cache.
