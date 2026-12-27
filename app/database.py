"""SQLite storage: listings, dedupe, applications, runs, audit log.

KISS on purpose: one file, no server, no migration framework. The dashboard
(PostgreSQL) mirrors the same statuses so the two never disagree about meaning.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

STATUSES = ("new", "matched", "queued", "applied", "manual_action", "skipped", "expired", "failed", "flagged")
APP_STATUSES = ("draft", "awaiting_approval", "approved", "sent", "rejected", "replied", "interview", "rejected_by_employer", "failed", "dry_run")

SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_key TEXT NOT NULL,
    external_id TEXT,
    fingerprint TEXT NOT NULL UNIQUE,
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    employer TEXT NOT NULL DEFAULT 'Unknown employer',
    location TEXT NOT NULL DEFAULT 'Malawi',
    posted_at TEXT,
    deadline TEXT,
    deadline_text TEXT,
    description TEXT NOT NULL DEFAULT '',
    apply_method TEXT NOT NULL DEFAULT 'unknown',
    apply_target TEXT,
    instructions TEXT,
    status TEXT NOT NULL DEFAULT 'new',
    score INTEGER,
    score_reason TEXT,
    score_engine TEXT,
    scam_flags TEXT NOT NULL DEFAULT '[]',
    skip_reason TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    notes TEXT
);
CREATE INDEX IF NOT EXISTS idx_listings_status ON listings(status);
CREATE INDEX IF NOT EXISTS idx_listings_score ON listings(score DESC);

CREATE TABLE IF NOT EXISTS applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id INTEGER NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
    subject TEXT NOT NULL,
    body_text TEXT NOT NULL,
    attachments TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'draft',
    approval_mode TEXT NOT NULL DEFAULT 'A',
    score_snapshot INTEGER,
    scheduled_for TEXT,
    sent_at TEXT,
    gmail_message_id TEXT,
    dry_run INTEGER NOT NULL DEFAULT 1,
    reply_status TEXT,
    reply_snippet TEXT,
    reply_at TEXT,
    decision_note TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_applications_status ON applications(status);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    started_at TEXT NOT NULL,
    finished_at TEXT,
    duration_ms INTEGER,
    stats TEXT NOT NULL DEFAULT '{}',
    log TEXT NOT NULL DEFAULT '',
    error TEXT
);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL DEFAULT 'telegram',
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    action_url TEXT,
    severity TEXT NOT NULL DEFAULT 'info',
    delivered INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT NOT NULL DEFAULT 'system',
    action TEXT NOT NULL,
    entity TEXT NOT NULL,
    entity_id INTEGER,
    detail TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

_STOP = {"ltd", "limited", "plc", "inc", "the", "mwi", "malawi"}


def fingerprint(employer: str, title: str, location: str) -> str:
    """Cross-source dedupe key.

    The same job posted on JobSearch Malawi, ntchito.com and a LinkedIn alert
    produces the same fingerprint, so it is stored once and applied to once.
    """
    def norm(value: str) -> str:
        words = [w for w in re.sub(r"[^a-z0-9 ]", " ", value.lower()).split() if w and w not in _STOP]
        return " ".join(words)

    return hashlib.sha1(f"{norm(employer)}::{norm(title)}::{norm(location)}".encode()).hexdigest()[:20]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
                # Remove outdated free-email warnings without clearing genuine scam flags.
        free_mail_warnings = {
            "application address is a free-mail account",
            "free-mail recruiter for a professional role",
        }

        rows = self.conn.execute(
            "SELECT id, scam_flags, status, skip_reason FROM listings"
        ).fetchall()

        for row in rows:
            try:
                flags = json.loads(row["scam_flags"] or "[]")
            except (TypeError, ValueError):
                continue

            if not isinstance(flags, list):
                continue

            remaining = [
                flag for flag in flags
                if str(flag).strip() not in free_mail_warnings
            ]

            if len(remaining) == len(flags):
                continue

            self.conn.execute(
                "UPDATE listings SET scam_flags=? WHERE id=?",
                (json.dumps(remaining), row["id"])
            )

            if (
                not remaining
                and row["status"] == "flagged"
                and row["skip_reason"]
                and (
                    "scam" in row["skip_reason"].lower()
                    or "free-mail" in row["skip_reason"].lower()
                )
            ):
                self.conn.execute(
                    "UPDATE listings SET status='new', skip_reason=NULL WHERE id=?",
                    (row["id"],)
                )

        self.conn.commit()

    # -- listings ----------------------------------------------------------
    def upsert_listing(self, row: dict[str, Any]) -> tuple[int, bool]:
        """Insert a listing if its fingerprint is new. Returns (id, created).

        Dedupe by fingerprint (cross-source) first, then by (source_key,
        external_id) so a source that enriches employer/location on a later run
        cannot insert the same advert a second time.
        """
        fp = row["fingerprint"]
        existing = self.conn.execute("SELECT id FROM listings WHERE fingerprint=?", (fp,)).fetchone()
        if existing is None and row.get("source_key") and row.get("external_id"):
            existing = self.conn.execute(
                "SELECT id FROM listings WHERE source_key=? AND external_id=?",
                (row["source_key"], row["external_id"]),
            ).fetchone()
        if existing:
            self.conn.execute(
                "UPDATE listings SET last_seen_at=?, "
                "employer=CASE WHEN employer='Unknown employer' AND ?!='Unknown employer' THEN ? ELSE employer END, "
                "location=CASE WHEN location='Malawi' AND ?!='Malawi' THEN ? ELSE location END "
                "WHERE id=?",
                (
                    now_iso(),
                    row.get("employer", "Unknown employer"), row.get("employer", "Unknown employer"),
                    row.get("location", "Malawi"), row.get("location", "Malawi"),
                    existing["id"],
                ),
            )
            self.conn.commit()
            return int(existing["id"]), False
        values = dict(row)
        values.setdefault("first_seen_at", now_iso())
        values.setdefault("last_seen_at", now_iso())
        values.setdefault("status", "new")
        values["scam_flags"] = json.dumps(values.get("scam_flags") or [])
        cols = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        cur = self.conn.execute(f"INSERT INTO listings ({cols}) VALUES ({marks})", tuple(values.values()))
        self.conn.commit()
        return int(cur.lastrowid), True

    def listing(self, listing_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM listings WHERE id=?", (listing_id,)).fetchone()
        return dict(row) if row else None

    def listings_by_status(self, statuses: Iterable[str], limit: int = 200) -> list[dict[str, Any]]:
        qs = ",".join("?" for _ in list(statuses))
        rows = self.conn.execute(
            f"SELECT * FROM listings WHERE status IN ({qs}) ORDER BY score DESC NULLS LAST, id DESC LIMIT ?",
            (*statuses, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def set_listing(self, listing_id: int, **fields: Any) -> None:
        if not fields:
            return
        if "scam_flags" in fields and not isinstance(fields["scam_flags"], str):
            fields["scam_flags"] = json.dumps(fields["scam_flags"] or [])
        assignments = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE listings SET {assignments} WHERE id=?", (*fields.values(), listing_id))
        self.conn.commit()

    def expire_stale(self) -> int:
        cutoff = datetime.now(timezone.utc)
        rows = self.conn.execute(
            "SELECT id, deadline FROM listings WHERE status IN ('new','matched','queued') AND deadline IS NOT NULL"
        ).fetchall()
        n = 0
        for r in rows:
            try:
                dl = datetime.fromisoformat(r["deadline"])
            except ValueError:
                continue
            if dl.tzinfo is None:
                dl = dl.replace(tzinfo=timezone.utc)
            if dl < cutoff:
                self.set_listing(int(r["id"]), status="expired", skip_reason="Deadline has passed")
                n += 1
        return n

    # -- applications ------------------------------------------------------
    def create_application(self, **fields: Any) -> int:
        fields.setdefault("created_at", now_iso())
        fields.setdefault("status", "draft")
        fields["attachments"] = json.dumps(fields.get("attachments") or [])
        cols = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        cur = self.conn.execute(f"INSERT INTO applications ({cols}) VALUES ({marks})", tuple(fields.values()))
        self.conn.commit()
        return int(cur.lastrowid)

    def application(self, app_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM applications WHERE id=?", (app_id,)).fetchone()
        if not row:
            return None
        data = dict(row)
        data["attachments"] = json.loads(data.get("attachments") or "[]")
        return data

    def applications_since(self, hours: int = 24) -> list[dict[str, Any]]:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
        rows = self.conn.execute("SELECT * FROM applications WHERE created_at >= ?", (cutoff,)).fetchall()
        return [dict(r) for r in rows]

    def sent_today_count(self, day_start_iso: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM applications WHERE sent_at IS NOT NULL AND sent_at >= ?",
            (day_start_iso,),
        ).fetchone()
        return int(row["n"] if row else 0)

    def active_drafts_since(self, day_start_iso: str) -> int:
        """Unsent drafts created today that are waiting for approval or sending."""
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM applications "
            "WHERE created_at >= ? AND sent_at IS NULL "
            "AND status IN ('draft','awaiting_approval','approved','dry_run')",
            (day_start_iso,),
        ).fetchone()
        return int(row["n"] if row else 0)

    def already_applied_listing_ids(self) -> set[int]:
        """Listings that already have an application (never draft them twice)."""
        rows = self.conn.execute("SELECT DISTINCT listing_id FROM applications").fetchall()
        return {int(r["listing_id"]) for r in rows}

    def applications_for_reply_scan(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT a.*, l.employer, l.title FROM applications a JOIN listings l ON l.id=a.listing_id "
            "WHERE a.status IN ('sent','approved','replied')"
        ).fetchall()
        return [dict(r) for r in rows]

    def set_application(self, app_id: int, **fields: Any) -> None:
        if not fields:
            return
        if "attachments" in fields and not isinstance(fields["attachments"], str):
            fields["attachments"] = json.dumps(fields["attachments"] or [])
        assignments = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE applications SET {assignments} WHERE id=?", (*fields.values(), app_id))
        self.conn.commit()

    # -- runs, notifications, audit ---------------------------------------
    def start_run(self, kind: str) -> int:
        cur = self.conn.execute("INSERT INTO runs (kind, status, started_at, log) VALUES (?,?,?,?)", (kind, "running", now_iso(), ""))
        self.conn.commit()
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, status: str, stats: dict[str, Any], log: str, error: str | None = None) -> None:
        started = self.conn.execute("SELECT started_at FROM runs WHERE id=?", (run_id,)).fetchone()
        duration = None
        if started:
            try:
                duration = int((datetime.fromisoformat(now_iso()) - datetime.fromisoformat(started["started_at"])).total_seconds() * 1000)
            except ValueError:
                duration = None
        self.conn.execute(
            "UPDATE runs SET status=?, finished_at=?, duration_ms=?, stats=?, log=?, error=? WHERE id=?",
            (status, now_iso(), duration, json.dumps(stats), log, error, run_id),
        )
        self.conn.commit()

    def add_notification(self, kind: str, title: str, body: str, severity: str = "info",
                         action_url: str | None = None, channel: str = "telegram", delivered: bool = False) -> int:
        cur = self.conn.execute(
            "INSERT INTO notifications (channel, kind, title, body, action_url, severity, delivered, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (channel, kind, title, body, action_url, severity, 1 if delivered else 0, now_iso()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def audit(self, action: str, entity: str, detail: dict[str, Any] | None = None, entity_id: int | None = None, actor: str = "system") -> None:
        self.conn.execute(
            "INSERT INTO audit_log (actor, action, entity, entity_id, detail, created_at) VALUES (?,?,?,?,?,?)",
            (actor, action, entity, entity_id, json.dumps(detail or {}), now_iso()),
        )
        self.conn.commit()

    def get_state(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_state(self, key: str, value: str) -> None:
        self.conn.execute("INSERT INTO state (key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
        self.conn.commit()

    def counts(self) -> dict[str, int]:
        rows = self.conn.execute("SELECT status, COUNT(*) AS n FROM listings GROUP BY status").fetchall()
        return {r["status"]: int(r["n"]) for r in rows}

    def close(self) -> None:
        self.conn.close()
