# Ntchito Pilot on GitHub Actions (5-minute Telegram checks, no card, no PC)

Free, no payment, no billing address, PC stays off. Your GitHub account is enough.
The code lives in a **Public** repo (unlimited free Actions minutes); **your CV, ID, certificates and profile live in a separate Private repo** that the workflow downloads at runtime with a token. Nothing personal is ever public.

**What you get**
- Telegram check every **5 minutes** -> handles job links, pasted text, screenshots sent to `@densanjobsbot`, plus your Approve/Reject taps.
- Job scrapes 3x/weekdays (08:00, 12:00, 16:00 Malawi time) -> drafts -> Telegram approval card.
- Approval mode A: **no email goes out until you tap Approve** in Telegram.

**Realistic delay:** GitHub schedules can run 5–15 minutes after you send a message (sometimes a bit longer when GitHub is busy). This is not instant, but it is close and costs nothing.

---

## Step 1: Create a GitHub account
https://github.com/signup — email + password only. No card, no address.

## Step 2: Create TWO repositories
1. **Public** repo named `ntchito-pilot` — for the code only.
   - Click **+ -> New repository**, name `ntchito-pilot`, select **Public**, no README/licence, **Create repository**.
2. **Private** repo named `ntchito-pilot-private` — for your personal documents only.
   - Same steps, name `ntchito-pilot-private`, select **Private**, **Create repository**.

## Step 3: Upload the two prepared folders from your PC
On your PC I prepared two clean folders (no `.env`, no tokens, no database):

- **Into the PUBLIC `ntchito-pilot` repo**, drag the contents of:
  `C:\Users\LATITUDE 5300\Downloads\autopy 2 draftfixed\ntchito-pilot-fixed\deploy\github-upload`
  (includes hidden `.github` folder — select all with Ctrl+A inside the folder)
- **Into the PRIVATE `ntchito-pilot-private` repo**, drag the contents of:
  `C:\Users\LATITUDE 5300\Downloads\autopy 2 draftfixed\ntchito-pilot-fixed\deploy\github-private-upload`
  (`documents/` folder + `data/profile.json`)

Use **"uploading an existing file"** / **Add file -> Upload files**, then **Commit changes**.

## Step 4: Create a token so the public workflow can read the private repo
1. GitHub top-right avatar -> **Settings** -> **Developer settings** -> **Personal access tokens** -> **Tokens (fine-grained)** -> **Generate new token**.
2. Name: `ntchito-docs`, Expiration: **No expiration** (or 1 year), Repository access: **Only select repositories** -> choose `ntchito-pilot-private`.
3. Permissions -> **Repository permissions** -> **Contents**: **Read-only**.
4. **Generate token** and **copy it** (it's shown only once).

## Step 5: Add secrets and variables (in the PUBLIC `ntchito-pilot` repo)
Go to **Settings -> Secrets and variables -> Actions**.

**Secrets -> New repository secret:**
| Secret name | Value |
|---|---|
| `TELEGRAM_BOT_TOKEN` | from `.env` on your PC |
| `TELEGRAM_CHAT_ID` | from `.env` on your PC |
| `TELEGRAM_APPROVER_ID` | from `.env` on your PC |
| `GMAIL_CLIENT_SECRET` | whole text of `credentials/client_secret.json` |
| `GMAIL_TOKEN` | whole text of `credentials/token.json` |
| `DOCS_REPO_TOKEN` | the fine-grained token from Step 4 |

**Variables -> New repository variable:**
| Variable name | Value |
|---|---|
| `PRIVATE_DOCS_REPO` | `YOUR_GITHUB_USERNAME/ntchito-pilot-private` |
| `JOBBOT_FORCE_DRY_RUN` | `0` (real sending; you still approve every email) |
| `GMAIL_ADDRESS` | `danielmikwala@gmail.com` |

**Never paste secrets into chat or commit them to a repo.**

## Step 6: Enable and test
- **Actions** tab -> **"I understand my workflows, go ahead and enable them"**.
- Select **telegram-intake** -> **Run workflow** -> **Run workflow**. Wait ~1 minute, check the green tick.
- Send a test job advert (text, link or screenshot) to `@densanjobsbot`. Within ~5–15 minutes (or press **Run workflow** again immediately) you should get the draft card with **✅ Approve & send**.
- Tap **Approve** — the email goes out on that run.
- Check **jobbot** workflow too (scrapes 3x/day, or Run workflow manually).

## Step 7: Stop the PC autopilot
Close/stop `AUTOPILOT.bat` on your PC so only GitHub polls Telegram. Two pollers on the same bot token will fight over updates.

---

## Good to know
- **Gmail OAuth token (Testing mode) lasts 7 days.** When it expires, run `python -m app.gmail_auth` on your PC and replace the `GMAIL_TOKEN` secret with the new `credentials/token.json` text. Telegram gets an error alert when this happens.
- **Free minutes:** public repos have unlimited free Actions minutes. The 5-minute intake + 3 weekday pipeline runs fit easily.
- **State:** `data/jobbot.db` is restored from the Actions cache each run and saved back, so dedupe and sent history persist.
