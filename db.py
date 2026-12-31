"""The event inbox (Stage 1), timers (Stage 2), outbox (Stage 4) and approvals (Stage 5), in one SQLite file.

Why a table and not "just call the agent"? Two failure modes:
  1. Two webhooks arrive together and start two competing runs.
  2. The process crashes mid-run and the event is lost forever.
A durable table fixes both: events wait here until a single worker finishes them.
"""

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

DB_PATH = os.getenv("DB_PATH", "watcher.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL,              -- 'github', later 'gitlab', 'timer', 'telegram'
    source_id   TEXT NOT NULL,              -- the sender's unique delivery ID, for deduplication
    kind        TEXT NOT NULL,              -- e.g. 'pipeline_failed'
    payload     TEXT NOT NULL,              -- the trimmed event as JSON
    status      TEXT NOT NULL DEFAULT 'pending',   -- pending | running | done | failed
    result      TEXT,                       -- the agent's answer or the error
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    UNIQUE (source, source_id)
);

-- Stage 2: timers. Kept apart from the inbox, which only holds work that is ready now.
CREATE TABLE IF NOT EXISTS timers (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,              -- 'follow_up' (one-off) | 'schedule' (recurring)
    purpose     TEXT NOT NULL,              -- 'check_outcome' | 'agent_follow_up' | 'daily_summary'
    dedup_key   TEXT UNIQUE,                -- stops the same timer being created twice
    due_at      TEXT NOT NULL,              -- UTC ISO 8601
    recurrence  TEXT,                       -- schedules only: 'daily@08:00' or 'every:30m'
    payload     TEXT NOT NULL,              -- JSON handed to the event when the timer fires
    status      TEXT NOT NULL DEFAULT 'pending',   -- pending | done | cancelled
    fired_count INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- Stage 4: the outbox. The worker writes messages here; only the dispatcher talks to Telegram.
CREATE TABLE IF NOT EXISTS outbox (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT NOT NULL,          -- 'alert' | 'follow_up' | 'summary' | 'test'
    dedup_key       TEXT UNIQUE,            -- one message per failure, per summary
    text            TEXT NOT NULL,          -- already redacted
    meta            TEXT NOT NULL,          -- JSON: provider, repo, run_id, job_id, category, action
    status          TEXT NOT NULL DEFAULT 'pending',   -- pending | sent | failed
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT NOT NULL,          -- UTC ISO 8601
    last_error      TEXT,
    sent_at         TEXT,
    message_id      INTEGER,                -- Telegram's ID for the delivered message
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

-- Stage 5: one row per answered alert. The primary key makes a second tap a no-op.
CREATE TABLE IF NOT EXISTS approvals (
    outbox_id     INTEGER PRIMARY KEY,      -- the alert that was answered
    decision      TEXT NOT NULL,            -- approved | rejected | edited | no_response
    edited_action TEXT,                     -- when edited: retry | ignore | fix
    decided_at    TEXT NOT NULL
);

-- Stage 5b: every request the CI proxy forwarded or refused. Written only by the proxy.
CREATE TABLE IF NOT EXISTS audit (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT NOT NULL,
    provider  TEXT NOT NULL,                -- github | gitlab
    method    TEXT NOT NULL,                -- GET | POST
    path      TEXT NOT NULL,                -- the API path, never a token
    purpose   TEXT,                         -- what the caller said it was for, e.g. 'read' or 'rerun'
    status    INTEGER,                      -- HTTP status returned to the caller
    allowed   INTEGER NOT NULL,             -- 1 forwarded, 0 refused by the allowlist
    error     TEXT
);

-- Small settings the watcher must remember across restarts (e.g. Telegram's update offset).
CREATE TABLE IF NOT EXISTS state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def connect():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)


def insert_event(source: str, source_id: str, kind: str, payload: dict) -> bool:
    """Add an event. Returns False if this exact delivery was already stored (a duplicate)."""
    with connect() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO events (source, source_id, kind, payload, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (source, source_id, kind, json.dumps(payload), _now(), _now()),
        )
        return cur.rowcount == 1


def count_events(source: str, source_id_prefix: str) -> int:
    """How many events from `source` have a source_id starting with the prefix.

    Also counts a source_id equal to the prefix without its trailing ':', the GitLab key format
    used before 18 Dec 2026 (project:pipeline:failed, with no finish time).
    """
    pattern = source_id_prefix.replace("%", "\\%").replace("_", "\\_") + "%"
    legacy = source_id_prefix.rstrip(":")
    with connect() as conn:
        return conn.execute("SELECT COUNT(*) FROM events WHERE source = ? AND (source_id LIKE ? ESCAPE '\\' "
                            "OR source_id = ?)", (source, pattern, legacy)).fetchone()[0]


def claim_pending(limit: int = 10) -> list[dict]:
    """Mark up to `limit` pending events as running and return them, oldest first."""
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")  # write lock, so nobody else claims the same rows
        rows = conn.execute(
            "SELECT * FROM events WHERE status = 'pending' ORDER BY id LIMIT ?", (limit,)
        ).fetchall()
        for r in rows:
            conn.execute(
                "UPDATE events SET status = 'running', updated_at = ? WHERE id = ?", (_now(), r["id"])
            )
    return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]


def finish(event_id: int, status: str, result: str) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE events SET status = ?, result = ?, updated_at = ? WHERE id = ?",
            (status, result, _now(), event_id),
        )


def requeue_stale() -> int:
    """On worker start-up, anything still 'running' was interrupted by a crash: retry it."""
    with connect() as conn:
        cur = conn.execute(
            "UPDATE events SET status = 'pending', updated_at = ? WHERE status = 'running'", (_now(),)
        )
        return cur.rowcount


# ---------- Stage 2: timers ----------

def add_timer(kind: str, purpose: str, due_at: str, payload: dict, recurrence: str | None = None,
              dedup_key: str | None = None) -> int | None:
    """Create a timer. Returns its ID, or None if a timer with the same dedup_key already exists."""
    with connect() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO timers (kind, purpose, dedup_key, due_at, recurrence, payload, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (kind, purpose, dedup_key, due_at, recurrence, json.dumps(payload), _now(), _now()),
        )
        return cur.lastrowid if cur.rowcount == 1 else None


def due_timers(now_iso: str) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM timers WHERE status = 'pending' AND due_at <= ? ORDER BY due_at", (now_iso,)
        ).fetchall()
    return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]


def fire_timer(timer_id: int, next_due: str | None) -> None:
    """Mark a timer as fired: one-off timers become done, schedules move to their next due time."""
    with connect() as conn:
        if next_due is None:
            conn.execute("UPDATE timers SET status = 'done', fired_count = fired_count + 1, updated_at = ? "
                         "WHERE id = ?", (_now(), timer_id))
        else:
            conn.execute("UPDATE timers SET due_at = ?, fired_count = fired_count + 1, updated_at = ? "
                         "WHERE id = ?", (next_due, _now(), timer_id))


def list_timers(status: str = "pending") -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM timers WHERE status = ? ORDER BY due_at", (status,)).fetchall()
    return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]


def count_timers(dedup_prefix: str) -> int:
    with connect() as conn:
        return conn.execute("SELECT COUNT(*) FROM timers WHERE dedup_key LIKE ?", (dedup_prefix + "%",)).fetchone()[0]


# ---------- Stage 4: outbox ----------

def add_outbox(kind: str, text: str, meta: dict, dedup_key: str | None = None) -> int | None:
    """Queue a message. Returns its id, or None if this dedup_key was already queued."""
    with connect() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO outbox (kind, dedup_key, text, meta, next_attempt_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (kind, dedup_key, text, json.dumps(meta), _now(), _now(), _now()),
        )
        return cur.lastrowid if cur.rowcount == 1 else None


def due_outbox(now_iso: str, limit: int = 10) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM outbox WHERE status = 'pending' AND next_attempt_at <= ? ORDER BY id LIMIT ?",
            (now_iso, limit),
        ).fetchall()
    return [dict(r) | {"meta": json.loads(r["meta"])} for r in rows]


def outbox_sent(msg_id: int, sent_at: str, message_id: int | None, attempts: int) -> None:
    with connect() as conn:
        conn.execute("UPDATE outbox SET status='sent', sent_at=?, message_id=?, attempts=?, last_error=NULL, "
                     "updated_at=? WHERE id=?", (sent_at, message_id, attempts, _now(), msg_id))


def outbox_retry(msg_id: int, attempts: int, next_attempt_at: str, error: str, give_up: bool) -> None:
    with connect() as conn:
        conn.execute("UPDATE outbox SET status=?, attempts=?, next_attempt_at=?, last_error=?, updated_at=? WHERE id=?",
                     ("failed" if give_up else "pending", attempts, next_attempt_at, error, _now(), msg_id))


def list_outbox(status: str | None = None, limit: int = 20) -> list[dict]:
    with connect() as conn:
        if status:
            rows = conn.execute("SELECT * FROM outbox WHERE status=? ORDER BY id DESC LIMIT ?", (status, limit)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM outbox ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def get_outbox(msg_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM outbox WHERE id = ?", (msg_id,)).fetchone()
    return dict(row) | {"meta": json.loads(row["meta"])} if row else None


def get_outbox_by_message_id(telegram_message_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM outbox WHERE message_id = ?", (telegram_message_id,)).fetchone()
    return dict(row) | {"meta": json.loads(row["meta"])} if row else None


# ---------- Stage 5: approvals and state ----------

def add_approval(outbox_id: int, decision: str, edited_action: str | None, decided_at: str) -> bool:
    """Record the answer to an alert. Returns False if it was already answered (first answer wins)."""
    with connect() as conn:
        cur = conn.execute("INSERT OR IGNORE INTO approvals (outbox_id, decision, edited_action, decided_at) "
                           "VALUES (?, ?, ?, ?)", (outbox_id, decision, edited_action, decided_at))
        return cur.rowcount == 1


def get_approval(outbox_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM approvals WHERE outbox_id = ?", (outbox_id,)).fetchone()
    return dict(row) if row else None


def get_state(key: str, default: str | None = None) -> str | None:
    with connect() as conn:
        row = conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_state(key: str, value: str) -> None:
    with connect() as conn:
        conn.execute("INSERT INTO state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (key, value))


def add_audit(provider: str, method: str, path: str, purpose: str | None, status: int | None,
              allowed: bool, error: str | None = None) -> None:
    with connect() as conn:
        conn.execute("INSERT INTO audit (ts, provider, method, path, purpose, status, allowed, error) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (_now(), provider, method, path, purpose, status,
                                                         int(allowed), error))


def list_audit(limit: int = 20) -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


# ---------- Telegram on proxy refusals (25 Dec 2026) ----------

def max_audit_id() -> int:
    with connect() as conn:
        return conn.execute("SELECT COALESCE(MAX(id), 0) FROM audit").fetchone()[0]


def refused_audit_after(last_id: int) -> list[dict]:
    """Refused proxy calls with an id above last_id, oldest first."""
    with connect() as conn:
        rows = conn.execute("SELECT * FROM audit WHERE allowed = 0 AND id > ? ORDER BY id", (last_id,)).fetchall()
    return [dict(r) for r in rows]


def add_outbox_with_state(kind: str, text: str, meta: dict, dedup_key: str, state: dict[str, str]) -> int | None:
    """Queue a message and save state in ONE transaction, so a crash can neither lose nor repeat it."""
    with connect() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO outbox (kind, dedup_key, text, meta, next_attempt_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (kind, dedup_key, text, json.dumps(meta), _now(), _now(), _now()),
        )
        for key, value in state.items():
            conn.execute("INSERT INTO state (key, value) VALUES (?, ?) "
                         "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
        return cur.lastrowid if cur.rowcount == 1 else None
