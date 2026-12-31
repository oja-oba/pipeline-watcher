"""Approvals (Stage 5a): your Telegram taps and replies, turned into decision records.

The same pattern as webhooks. poll() asks Telegram for new taps and messages and stores each one
as an inbox event (deduplicated by Telegram's update ID). The single worker then handles it with
handle_update(), exactly like a failure. Nothing here acts on CI yet: re-running comes in Stage 5b.

Only updates from TELEGRAM_CHAT_ID are accepted. No Telegram user ID, name or chat ID is ever
stored: in the decision log the human is always 'maintainer'.

What you can send:
  a tap on an alert's button      -> 'decided' (approved, rejected or edited), with response time
  /reason <why>, as a reply       -> 'annotated' on that alert's episode
  anything else                   -> a short help message
And when an alert gets no tap within DECISION_NO_RESPONSE_HOURS -> 'decided' no_response.
"""

import logging
from datetime import datetime, timezone

import db
from outbox import telegram
from research import decision_log
from research.detection import PROVIDERS
from research.redact import clip, redact
from timers.recurrence import parse_iso

OFFSET_KEY = "telegram_update_offset"
CHOICES = {  # button choice -> (decision, edited_action)
    "approve": ("approved", None),
    "reject": ("rejected", None),
    "retry": ("edited", "retry"),
    "ignore": ("edited", "ignore"),
    "fix": ("edited", "fix"),
}
HELP = ("I understand two things: a tap on an alert's buttons, and /reason followed by your words, "
        "sent as a reply to an alert.")

log = logging.getLogger("approvals")


def _now_iso(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")


# ---------- receiving (ticked by the worker) ----------

def poll(getter=telegram.get_updates, now: datetime | None = None) -> int:
    """Fetch new updates and store the ones from our chat as inbox events. Returns how many were stored."""
    offset = db.get_state(OFFSET_KEY)
    updates = getter(int(offset) if offset else None)
    stored = 0
    for update in updates:
        event = _trim(update, now)
        if event is not None and db.insert_event("telegram", str(update["update_id"]), "telegram", event):
            stored += 1
        # Advance only after storing: a crash in between re-fetches the update, and the
        # inbox's UNIQUE (source, source_id) drops the duplicate.
        db.set_state(OFFSET_KEY, str(update["update_id"] + 1))
    return stored


def _trim(update: dict, now: datetime | None) -> dict | None:
    """Keep what the watcher needs, drop who sent it. Updates from any other chat are ignored."""
    received_at = _now_iso(now)
    if "callback_query" in update:
        cq = update["callback_query"]
        message = cq.get("message") or {}
        if str((message.get("chat") or {}).get("id")) != telegram.chat_id():
            return None
        if str((cq.get("from") or {}).get("id")) != telegram.chat_id():
            return None
        return {"type": "tap", "callback_id": cq["id"], "data": cq.get("data", ""),
                "message_id": message.get("message_id"), "received_at": received_at}
    if "message" in update:
        message = update["message"]
        if str((message.get("chat") or {}).get("id")) != telegram.chat_id():
            return None
        if str((message.get("from") or {}).get("id")) != telegram.chat_id():
            return None
        reply_to = (message.get("reply_to_message") or {}).get("message_id")
        return {"type": "message", "text": message.get("text", ""), "reply_to": reply_to,
                "received_at": received_at}
    return None


# ---------- handling (called by the worker for each 'telegram' event) ----------

def handle_update(payload: dict) -> str:
    if payload["type"] == "tap":
        return handle_tap(payload)
    return handle_message(payload)


def handle_tap(p: dict) -> str:
    parts = p["data"].split(":")
    if len(parts) != 3 or parts[0] != "d" or parts[2] not in CHOICES or not parts[1].isdigit():
        _safe(telegram.answer_callback, p["callback_id"], "I don't recognise that button.")
        return f"unknown button data {p['data']!r}"
    msg = db.get_outbox(int(parts[1]))
    if msg is None or not msg["meta"].get("buttons"):
        _safe(telegram.answer_callback, p["callback_id"], "That alert is not waiting for an answer.")
        return "tap on an alert without buttons"
    decision, edited_action = CHOICES[parts[2]]
    result = record_decision(msg, decision, edited_action, p["received_at"])
    if result is None:
        previous = db.get_approval(msg["id"])
        _safe(telegram.answer_callback, p["callback_id"], f"Already recorded: {previous['decision']}.")
        return "second tap ignored"
    _safe(telegram.answer_callback, p["callback_id"], result["notice"])
    _safe(telegram.edit_message, msg["message_id"], msg["text"] + "\n\n" + result["line"])
    if result["rerun"]:
        return result["line"] + " " + apply_retry(msg)
    return result["line"]


def apply_retry(msg: dict) -> str:
    """Re-run the failed jobs after the maintainer said yes, and record what happened."""
    m = msg["meta"]
    common = dict(provider=m["provider"], repo=m["repo"], run_id=m["run_id"], job_id=m.get("job_id"))
    try:
        new_run_id = PROVIDERS[m["provider"]].rerun(m["repo"], m["run_id"])
    except Exception as exc:  # proxy down, token lacks the scope, run too old to re-run...
        error = clip(redact(f"{type(exc).__name__}: {exc}"), 300, 1)
        decision_log.write("applied", **common, applied=False, action_taken="retry", applied_by="human",
                           new_run_id=None, error=error)
        _safe(telegram.send, f"Re-run FAILED for {m['repo']} run {m['run_id']}: {error}")
        return f"re-run failed: {error}"
    decision_log.write("applied", **common, applied=True, action_taken="retry", applied_by="human",
                       new_run_id=new_run_id, error=None)
    _safe(telegram.send, f"Re-running the failed jobs of {m['repo']} run {new_run_id}. "
                         "I'll check the result and it will be in the daily summary.")
    return f"re-run started ({new_run_id})"


def record_decision(msg: dict, decision: str, edited_action: str | None, decided_at: str) -> dict | None:
    """Store the first answer to an alert and write the 'decided' record. None if already answered."""
    if not db.add_approval(msg["id"], decision, edited_action, decided_at):
        return None
    response = None
    if decision != "no_response" and msg.get("sent_at"):
        response = max(0.0, (parse_iso(decided_at) - parse_iso(msg["sent_at"])).total_seconds())
    m = msg["meta"]
    decision_log.write("decided", provider=m["provider"], repo=m["repo"], run_id=m["run_id"], job_id=m.get("job_id"),
                       decision=decision, response_seconds=response, edited_action=edited_action,
                       edited_detail=None, reason=None, decided_by="maintainer")
    after = f" after {_human(response)}" if response is not None else ""
    rerun = (decision == "approved" and m["action"] == "retry") or (decision == "edited" and edited_action == "retry")
    if decision == "approved" and m["action"] == "retry":
        line = f"APPROVED by you{after}. Re-running the failed jobs now."
    elif decision == "approved":
        line = f"NOTED: you'll fix it{after}."
    elif decision == "rejected":
        line = f"REJECTED by you{after}. Reply /reason ... to say why (optional)."
    elif decision == "edited":
        line = f"CHANGED by you{after}: {edited_action} instead of {m['action']}."
        line += " Re-running the failed jobs now." if rerun else " Reply /reason ... to say why (optional)."
    else:
        line = f"NO ANSWER within {_human(decision_log.NO_RESPONSE_AFTER.total_seconds())}; recorded as no response."
    return {"line": line, "notice": f"Recorded: {decision}", "rerun": rerun}


def handle_message(p: dict) -> str:
    text = (p.get("text") or "").strip()
    if text.lower().startswith("/reason"):
        reason = text[len("/reason"):].strip()
        msg = db.get_outbox_by_message_id(p["reply_to"]) if p.get("reply_to") else None
        if not reason or msg is None or msg["kind"] not in ("alert", "follow_up"):
            _safe(telegram.send, "To add a reason, reply to the alert itself with: /reason your words")
            return "reason without an alert"
        m = msg["meta"]
        refers_to = "decided" if db.get_approval(msg["id"]) else "outcome"
        decision_log.write("annotated", provider=m["provider"], repo=m["repo"], run_id=m["run_id"],
                           job_id=m.get("job_id"), reason=clip(redact(reason), 500, None), refers_to=refers_to)
        _safe(telegram.send, "Noted. Your reason is in the decision log.")
        return "reason recorded"
    _safe(telegram.send, HELP)
    return "help sent"


def handle_timeout(data: dict, now: datetime | None = None) -> str:
    """Fired by the timer DECISION_NO_RESPONSE_HOURS after an alert was delivered."""
    msg = db.get_outbox(data["outbox_id"])
    if msg is None:
        return "alert not found"
    result = record_decision(msg, "no_response", None, _now_iso(now))
    if result is None:
        return "already answered"
    _safe(telegram.edit_message, msg["message_id"], msg["text"] + "\n\n" + result["line"])
    return result["line"]


def _human(seconds: float) -> str:
    if seconds < 90:
        return f"{int(seconds)} s"
    if seconds < 5400:
        return f"{round(seconds / 60)} min"
    return f"{round(seconds / 3600, 1)} h"


def _safe(fn, *args) -> None:
    """Telegram courtesy calls (toasts, edits, help) must never fail the event: the record is what matters."""
    try:
        fn(*args)
    except telegram.TelegramError as exc:
        log.warning("telegram call %s failed: %s", fn.__name__, exc)
