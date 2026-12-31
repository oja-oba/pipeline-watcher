"""A Telegram message whenever the CI proxy refuses a call (25 Dec 2026).

The proxy stays as it was: it holds the CI tokens and nothing else, and it already writes every
refused call to the audit table. It gets no Telegram token. The worker ticks this module: it reads
refused rows it has not handled yet and queues ONE outbox message for them. The dispatcher sends it
with its usual retries.

Three rules:
  1. At most one message per minute, with up to 5 refusals and "and N more". Refusals that arrive
     inside the minute wait in the audit table and go in the next message. Nothing is dropped.
  2. Everything in a refused request is untrusted: any local process can send the proxy any path,
     provider or purpose. Each field is redacted, stripped of control characters, cut to a safe
     length, and sent as plain text (telegram.send never sets parse_mode).
  3. The last audit row handled and the time of the last message live in the state table, saved
     in the same transaction as the queued message. A restart neither repeats nor misses a refusal.
     On the very first run, refusals already in the table are skipped, so old history is not sent.
"""

import logging
from datetime import datetime, timedelta, timezone

import db
from research.redact import clip, redact
from timers.recurrence import parse_iso

LAST_ID_KEY = "proxy_refusals_last_audit_id"
LAST_QUEUED_KEY = "proxy_refusals_last_queued_at"
MIN_INTERVAL = timedelta(minutes=1)
MAX_LINES = 5
FIELD_CHARS = {"provider": 20, "method": 10, "path": 200, "error": 200, "purpose": 40}

log = logging.getLogger("refusals")


def _now_iso(now: datetime) -> str:
    return now.isoformat(timespec="seconds")


def clean(value, limit: int) -> str:
    """Untrusted text to one safe, short, plain line."""
    text = redact(str(value or "")) or ""
    text = "".join(c if c.isprintable() else "?" for c in text)  # newlines, tabs, bidi and other controls
    return clip(text, limit, 1) or "-"


def render(rows: list[dict]) -> str:
    total = len(rows)
    head = (f"CI PROXY REFUSED {total} call{'s' if total != 1 else ''}. "
            "Nothing was sent to GitHub or GitLab.")
    lines = [head]
    for r in rows[:MAX_LINES]:
        f = {k: clean(r.get(k), n) for k, n in FIELD_CHARS.items()}
        lines.append(f"\n{r['ts'][11:19]} UTC  {f['method']} {f['provider']} {f['path']}\n"
                     f"Why: {f['error']}" + (f"\nPurpose given: {f['purpose']}" if r.get("purpose") else ""))
    if total > MAX_LINES:
        lines.append(f"\n…and {total - MAX_LINES} more. See: python -m proxy.ci_proxy audit")
    return "\n".join(lines)


def tick(now: datetime | None = None) -> int | None:
    """Queue one message for new refusals if the minute allows. Returns the outbox id, or None."""
    now = now or datetime.now(timezone.utc)
    last_id = db.get_state(LAST_ID_KEY)
    if last_id is None:  # first run ever: start from here, do not replay old refusals
        db.set_state(LAST_ID_KEY, str(db.max_audit_id()))
        return None
    last_queued = db.get_state(LAST_QUEUED_KEY)
    if last_queued and now - parse_iso(last_queued) < MIN_INTERVAL:
        return None
    rows = db.refused_audit_after(int(last_id))
    if not rows:
        return None
    first, last = rows[0]["id"], rows[-1]["id"]
    msg_id = db.add_outbox_with_state(
        "refusal", render(rows), {"first_audit_id": first, "last_audit_id": last, "count": len(rows)},
        dedup_key=f"refusal:{first}-{last}",
        state={LAST_ID_KEY: str(last), LAST_QUEUED_KEY: _now_iso(now)})
    log.info("queued a Telegram message for %s refused proxy call(s) (audit %s to %s)", len(rows), first, last)
    return msg_id
