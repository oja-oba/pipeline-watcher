"""Outbox dispatcher (Stage 4): delivers queued messages to Telegram, with retries.

The worker never talks to Telegram. It queues a message in the outbox table and moves on; this
dispatcher, ticked inside the worker loop, sends what is due. A Telegram outage therefore never
blocks a diagnosis, and nothing is lost: an unsent message waits in the table.

Every pipeline failure is sent (decision 9 Dec 2026): there is no quiet mode.

Run by hand:
    python -m outbox.dispatcher test    send a test message to check the bot
    python -m outbox.dispatcher list    show the last messages and their status
"""

import logging
import sys
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

load_dotenv()
import config  # noqa: E402
config.load_or_exit()  # Stage 7: watcher.yaml, under the environment and .env

import db  # noqa: E402
from agent import memory_files  # noqa: E402
from agent.policy import decide_mode  # noqa: E402
from outbox import telegram  # noqa: E402
from research import decision_log  # noqa: E402
from research.redact import clip, redact  # noqa: E402
from timers.recurrence import to_iso  # noqa: E402

BACKOFF_SECONDS = [60, 300, 900, 3600]  # wait after failed attempts 1 to 4
MAX_ATTEMPTS = 5
EPISODE_KINDS = {"alert", "follow_up"}   # these write a 'notified' decision record

# Stage 5: the buttons under an alert, by proposed action. Only proposals that need approval get them.
# Each choice maps to a decision in inbox/approvals.py.
BUTTONS = {
    "retry": [[("Approve retry", "approve"), ("Reject", "reject")], [("Ignore instead", "ignore")]],
    "fix": [[("I'll fix it", "approve"), ("Reject", "reject")], [("Retry instead", "retry")]],
}

log = logging.getLogger("outbox")
_warned_unconfigured = False


def _now_iso(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")


# ---------- queueing (called by the worker) ----------

def render_alert(payload: dict, report_text: str, kind: str = "alert", attempt: int | None = None) -> str:
    """The phone message: who failed and where, then the agent's report, then the link."""
    title = (f"FOLLOW-UP {attempt}: {payload['repo']}" if kind == "follow_up"
             else f"CI FAILED: {payload['repo']}")
    run_attempt = payload.get("run_attempt") or 1
    where = (f"{payload['provider']} · branch {payload.get('branch') or '?'} · run {payload['run_id']}"
             + (f" (attempt {run_attempt}, after a re-run)" if run_attempt > 1 else ""))
    text = f"{title}\n{where}\n\n{report_text.strip()}\n\n{payload.get('url') or ''}".strip()
    return clip(redact(text), telegram.MAX_CHARS, None)


def queue_alert(payload: dict, report_text: str, diagnosis: dict | None, kind: str = "alert",
                attempt: int | None = None) -> int | None:
    """Queue one message for a failure (or a follow-up). Deduplicated per episode and attempt.

    The key also says whether a diagnosis exists, and which attempt of the run failed. A redelivered
    webhook sends nothing new, but a real diagnosis that follows a "DIAGNOSIS FAILED" alert always
    gets through, and so does the failure of a re-run you approved (same run, next attempt).
    """
    episode = decision_log.episode_id(payload["provider"], payload["repo"], payload["run_id"])
    run_attempt = payload.get("run_attempt") or 1
    key = (f"{kind}:{episode}:a{run_attempt}" + (f":{attempt}" if attempt is not None else "")
           + (":diagnosed" if diagnosis else ":no_diagnosis"))
    action = (diagnosis or {}).get("proposed_action", "escalate")
    needs_answer = bool(diagnosis) and decide_mode(action)[0] == "approval_required"
    meta = {"provider": payload["provider"], "repo": payload["repo"], "run_id": payload["run_id"],
            "job_id": payload.get("job_id"), "category": (diagnosis or {}).get("category", "unknown"),
            "action": action, "buttons": BUTTONS.get(action) if needs_answer else None}
    return db.add_outbox(kind, render_alert(payload, report_text, kind, attempt), meta, dedup_key=key)


def queue_summary(text: str, key: str) -> int | None:
    return db.add_outbox("summary", clip(redact(text), telegram.MAX_CHARS, None), {}, dedup_key=f"summary:{key}")


# ---------- delivery (ticked by the worker) ----------

def tick(now: datetime | None = None, sender=telegram.send, configured=telegram.configured) -> int:
    """Send every due message once. Returns how many were delivered."""
    global _warned_unconfigured
    if not configured():
        if not _warned_unconfigured:
            log.warning("Telegram is not configured (TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID); "
                        "messages wait in the outbox until it is")
            _warned_unconfigured = True
        return 0
    now = now or datetime.now(timezone.utc)
    delivered = 0
    for msg in db.due_outbox(_now_iso(now)):
        attempts = msg["attempts"] + 1
        spec = msg["meta"].get("buttons")
        buttons = [[(label, f"d:{msg['id']}:{choice}") for label, choice in row] for row in spec] if spec else None
        try:
            message_id = sender(msg["text"], buttons)
        except telegram.TelegramError as exc:
            give_up = attempts >= MAX_ATTEMPTS or not exc.retry
            wait = BACKOFF_SECONDS[min(attempts, len(BACKOFF_SECONDS)) - 1]
            db.outbox_retry(msg["id"], attempts, _now_iso(now + timedelta(seconds=wait)), str(exc), give_up)
            log.warning("outbox %s: attempt %s failed (%s)%s", msg["id"], attempts, exc,
                        ", giving up" if give_up else f", retrying in {wait}s")
            if give_up:
                _record(msg, delivered=False, sent_at=None, attempts=attempts, error=str(exc))
            continue
        sent_at = _now_iso(now)
        db.outbox_sent(msg["id"], sent_at, message_id, attempts)
        _record(msg, delivered=True, sent_at=sent_at, attempts=attempts, error=None)
        if buttons:  # Stage 5: unanswered after the window -> 'no_response'
            due = to_iso(now + decision_log.NO_RESPONSE_AFTER)
            db.add_timer("follow_up", "approval_timeout", due, {"outbox_id": msg["id"]},
                         dedup_key=f"approval:{msg['id']}")
        delivered += 1
        log.info("outbox %s: sent %s to Telegram", msg["id"], msg["kind"])
    return delivered


def _record(msg: dict, delivered: bool, sent_at: str | None, attempts: int, error: str | None) -> None:
    """For failure messages: the 'notified' decision record, and a line in memory/reported.md."""
    if msg["kind"] not in EPISODE_KINDS:
        return
    m = msg["meta"]
    decision_log.write("notified", provider=m["provider"], repo=m["repo"], run_id=m["run_id"], job_id=m.get("job_id"),
                       channel="telegram", message_kind=msg["kind"], delivered=delivered, sent_at=sent_at,
                       attempts=attempts, error=error)
    if delivered:
        try:
            path = memory_files.ensure() / "reported.md"
            with path.open("a") as f:
                f.write(f"- {sent_at[:16].replace('T', ' ')} UTC {m['repo']} run {m['run_id']}: "
                        f"{m['category']}, proposed {m['action']} ({msg['kind']})\n")
        except OSError:
            log.exception("could not update memory/reported.md")


# ---------- CLI ----------

def main(argv: list[str]) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    db.init_db()
    command = argv[1] if len(argv) > 1 else "list"
    if command == "test":
        if not telegram.configured():
            sys.exit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env first.")
        try:
            message_id = telegram.send("Pipeline watcher is connected. Failures will arrive here.")
        except telegram.TelegramError as exc:
            sys.exit(f"Send failed: {exc}")
        print(f"Sent. Check Telegram (message {message_id}).")
    elif command == "list":
        for row in db.list_outbox():
            print(f"{row['id']:>4}  {row['kind']:<9} {row['status']:<8} attempts {row['attempts']}  "
                  f"{row['sent_at'] or row['last_error'] or ''}")
    else:
        sys.exit("usage: python -m outbox.dispatcher [test|list]")


if __name__ == "__main__":
    main(sys.argv)
