"""Stage 5a: buttons on alerts, taps and replies through the inbox, and the decision records they write."""

from datetime import datetime, timedelta, timezone

import pytest

import db
from conftest import read_log_lines
from inbox import approvals, worker
from outbox import dispatcher, telegram
from research import decision_log

CHAT = "424242"
REPO = "acme/shop-ci"
PAYLOAD = {"provider": "github", "repo": REPO, "run_id": 7001, "branch": "main",
           "url": "https://github.com/acme/shop-ci/actions/runs/7001"}
RETRY = {"failed": "test", "cause": "flaky timeout", "category": "flaky_or_timing", "proposed_action": "retry",
         "action_detail": "re-run", "confidence": "medium", "confidence_reason": "passed last time"}
FIX = {**RETRY, "category": "code_bug", "proposed_action": "fix"}
ESCALATE = {**RETRY, "proposed_action": "escalate"}
NOW = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=1)


@pytest.fixture
def tg(isolated, monkeypatch):
    """A fake Telegram: records what the watcher would have sent, answered or edited."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:" + "fake-token-for-tests-only-000000000")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", CHAT)
    calls = {"sent": [], "answered": [], "edited": []}
    monkeypatch.setattr(telegram, "send", lambda text, buttons=None: calls["sent"].append(text) or 1)
    monkeypatch.setattr(telegram, "answer_callback", lambda cid, text: calls["answered"].append(text))
    monkeypatch.setattr(telegram, "edit_message", lambda mid, text: calls["edited"].append(text))
    calls["reruns"] = []

    def fake_rerun(repo, run_id):
        calls["reruns"].append((repo, run_id))
        return run_id

    from ci import github, gitlab
    monkeypatch.setattr(github, "rerun", fake_rerun)
    monkeypatch.setattr(gitlab, "rerun", fake_rerun)
    return calls


def deliver(diagnosis, run_id=7001):
    """Queue and 'send' an alert; return its outbox row and the buttons Telegram got."""
    seen = {}

    def sender(text, buttons=None):
        seen["buttons"] = buttons
        return 555 + run_id

    dispatcher.queue_alert({**PAYLOAD, "run_id": run_id}, "FAILED: test", diagnosis)
    dispatcher.tick(NOW, sender=sender, configured=lambda: True)
    return db.list_outbox()[0], seen["buttons"]


def tap(outbox_id, choice, seconds_after=90, update_id=1):
    at = NOW + timedelta(seconds=seconds_after)
    return {"update_id": update_id, "callback_query": {
        "id": f"cb{update_id}", "data": f"d:{outbox_id}:{choice}",
        "from": {"id": int(CHAT)},
        "message": {"message_id": 555, "chat": {"id": int(CHAT)}}}}, at


def poll_and_handle(updates, now):
    approvals.poll(getter=lambda offset: updates, now=now)
    return worker.process_once(agent=None, detector=None)


def records(isolated, kind):
    return [r for r in read_log_lines(isolated) if r["record_type"] == kind]


# ---------- buttons ----------

def test_retry_and_fix_get_buttons_others_do_not(tg):
    _, buttons = deliver(RETRY, 1)
    assert [label for row in buttons for label, _ in row] == ["Approve retry", "Reject", "Ignore instead"]
    assert all(data.startswith("d:") for row in buttons for _, data in row)
    _, buttons = deliver(FIX, 2)
    assert [label for row in buttons for label, _ in row] == ["I'll fix it", "Reject", "Retry instead"]
    _, buttons = deliver(ESCALATE, 3)
    assert buttons is None


def test_alert_with_buttons_schedules_no_response_timer(tg):
    msg, _ = deliver(RETRY)
    assert any(t["purpose"] == "approval_timeout" and t["payload"]["outbox_id"] == msg["id"]
               for t in db.list_timers())


# ---------- taps ----------

def test_approve_tap_writes_decided_with_response_time(tg):
    msg, _ = deliver(RETRY)
    update, at = tap(msg["id"], "approve", seconds_after=90)
    poll_and_handle([update], at)
    (rec,) = records(tg_dir(), "decided")
    assert rec["decision"] == "approved" and rec["decided_by"] == "maintainer"
    assert rec["response_seconds"] == 90 and decision_log.validation_errors(rec) == []
    assert tg["answered"] == ["Recorded: approved"]
    assert "APPROVED by you after 2 min" in tg["edited"][0] and "Re-running the failed jobs now" in tg["edited"][0]


def test_second_tap_is_ignored(tg):
    msg, _ = deliver(RETRY)
    first, at = tap(msg["id"], "approve", update_id=1)
    second, _ = tap(msg["id"], "reject", update_id=2)
    poll_and_handle([first, second], at)
    assert [r["decision"] for r in records(tg_dir(), "decided")] == ["approved"]
    assert tg["answered"][-1] == "Already recorded: approved."


def test_edit_tap_records_the_new_action(tg):
    msg, _ = deliver(FIX)
    update, at = tap(msg["id"], "retry")
    poll_and_handle([update], at)
    (rec,) = records(tg_dir(), "decided")
    assert rec["decision"] == "edited" and rec["edited_action"] == "retry"


def test_taps_from_another_chat_are_dropped(tg):
    msg, _ = deliver(RETRY)
    update, at = tap(msg["id"], "approve")
    update["callback_query"]["message"]["chat"]["id"] = 999
    assert approvals.poll(getter=lambda offset: [update], now=at) == 0
    assert db.get_state(approvals.OFFSET_KEY) == "2"  # still consumed, so it is not fetched again


def test_tap_from_another_user_in_configured_chat_is_dropped(tg):
    msg, _ = deliver(RETRY)
    update, at = tap(msg["id"], "approve")
    update["callback_query"]["from"]["id"] = 999
    assert approvals.poll(getter=lambda offset: [update], now=at) == 0


def test_group_chat_tap_is_dropped_even_when_group_id_is_configured(tg, monkeypatch):
    monkeypatch.setattr(telegram, "chat_id", lambda: "-123456")
    update = {"update_id": 1, "callback_query": {"id": "cb", "data": "d:1:approve",
                "from": {"id": 424242}, "message": {"message_id": 555,
                "chat": {"id": -123456, "type": "group"}}}}
    assert approvals.poll(getter=lambda offset: [update], now=NOW) == 0


def test_same_update_twice_is_one_event(tg):
    msg, _ = deliver(RETRY)
    update, at = tap(msg["id"], "approve")
    assert approvals.poll(getter=lambda offset: [update], now=at) == 1
    assert approvals.poll(getter=lambda offset: [update], now=at) == 0


def test_forged_button_data_is_refused(tg):
    deliver(RETRY)
    for bad in ["d:999:approve", "d:1:delete_repo", "x:1:approve", "d:abc:approve"]:
        update = {"update_id": hash(bad) % 10000, "callback_query": {
            "id": "cb", "data": bad, "message": {"message_id": 1, "chat": {"id": int(CHAT)}}}}
        poll_and_handle([update], NOW)
    assert records(tg_dir(), "decided") == []


def test_nothing_stored_about_who_tapped(tg):
    msg, _ = deliver(RETRY)
    update, at = tap(msg["id"], "approve")
    update["callback_query"]["from"] = {"id": int(CHAT), "first_name": "Ada", "username": "ada_l"}
    approvals.poll(getter=lambda offset: [update], now=at)
    with db.connect() as conn:
        payload = conn.execute("SELECT payload FROM events WHERE source='telegram'").fetchone()[0]
    assert "Ada" not in payload and "ada_l" not in payload and str(int(CHAT)) not in payload


# ---------- replies ----------

def test_reason_reply_writes_annotated(tg):
    msg, _ = deliver(RETRY)
    update, at = tap(msg["id"], "reject", update_id=1)
    reason = {"update_id": 2, "message": {"chat": {"id": int(CHAT)}, "from": {"id": int(CHAT)},
                                          "text": "/reason it's the payment sandbox",
                                          "reply_to_message": {"message_id": msg["message_id"]}}}
    poll_and_handle([update, reason], at)
    (rec,) = records(tg_dir(), "annotated")
    assert rec["reason"] == "it's the payment sandbox" and rec["refers_to"] == "decided"
    assert decision_log.validation_errors(rec) == []


def test_reason_without_reply_explains_how(tg):
    msg = {"update_id": 1, "message": {"chat": {"id": int(CHAT)}, "from": {"id": int(CHAT)},
                                         "text": "/reason because"}}
    poll_and_handle([msg], NOW)
    assert records(tg_dir(), "annotated") == [] and "reply to the alert" in tg["sent"][-1]


def test_other_messages_get_help(tg):
    poll_and_handle([{"update_id": 1, "message": {"chat": {"id": int(CHAT)}, "from": {"id": int(CHAT)},
                                                      "text": "hi"}}], NOW)
    assert tg["sent"][-1] == approvals.HELP


def test_reason_from_another_user_is_dropped(tg):
    msg, _ = deliver(RETRY)
    reason = {"update_id": 1, "message": {"chat": {"id": int(CHAT)}, "from": {"id": 999},
            "text": "/reason forged", "reply_to_message": {"message_id": msg["message_id"]}}}
    assert approvals.poll(getter=lambda offset: [reason], now=NOW) == 0
    assert records(tg_dir(), "annotated") == []


# ---------- no response ----------

def test_no_answer_becomes_no_response(tg):
    msg, _ = deliver(RETRY)
    assert approvals.handle_timeout({"outbox_id": msg["id"]}) .startswith("NO ANSWER")
    (rec,) = records(tg_dir(), "decided")
    assert rec["decision"] == "no_response" and rec["response_seconds"] is None
    assert approvals.handle_timeout({"outbox_id": msg["id"]}) == "already answered"


def test_tap_after_no_response_is_refused(tg):
    msg, _ = deliver(RETRY)
    approvals.handle_timeout({"outbox_id": msg["id"]})
    update, at = tap(msg["id"], "approve")
    poll_and_handle([update], at)
    assert [r["decision"] for r in records(tg_dir(), "decided")] == ["no_response"]


def tg_dir():
    import os
    from pathlib import Path
    return Path(os.environ["DECISION_LOG_DIR"]).parent



# ---------- Stage 5b: acting on the approval ----------

def test_approved_retry_reruns_and_writes_applied(tg):
    msg, _ = deliver(RETRY)
    update, at = tap(msg["id"], "approve")
    poll_and_handle([update], at)
    assert tg["reruns"] == [(REPO, 7001)]
    (rec,) = records(tg_dir(), "applied")
    assert rec["applied"] is True and rec["action_taken"] == "retry" and rec["applied_by"] == "human"
    assert rec["new_run_id"] == 7001 and decision_log.validation_errors(rec) == []
    assert "Re-running the failed jobs" in tg["sent"][-1]


def test_fix_edited_to_retry_also_reruns(tg):
    msg, _ = deliver(FIX)
    update, at = tap(msg["id"], "retry")
    poll_and_handle([update], at)
    assert tg["reruns"] == [(REPO, 7001)] and records(tg_dir(), "applied")[0]["applied"] is True


@pytest.mark.parametrize("diagnosis,choice", [(RETRY, "reject"), (RETRY, "ignore"), (FIX, "approve"), (FIX, "reject")])
def test_nothing_else_touches_ci(tg, diagnosis, choice):
    msg, _ = deliver(diagnosis)
    update, at = tap(msg["id"], choice)
    poll_and_handle([update], at)
    assert tg["reruns"] == [] and records(tg_dir(), "applied") == []


def test_second_approval_never_reruns_twice(tg):
    msg, _ = deliver(RETRY)
    first, at = tap(msg["id"], "approve", update_id=1)
    second, _ = tap(msg["id"], "approve", update_id=2)
    poll_and_handle([first, second], at)
    assert len(tg["reruns"]) == 1


def test_failed_rerun_is_recorded_and_reported(tg, monkeypatch):
    from ci import github

    def broken(repo, run_id):
        raise PermissionError("Resource not accessible by personal access token")

    monkeypatch.setattr(github, "rerun", broken)
    msg, _ = deliver(RETRY)
    update, at = tap(msg["id"], "approve")
    poll_and_handle([update], at)
    (rec,) = records(tg_dir(), "applied")
    assert rec["applied"] is False and "not accessible" in rec["error"]
    assert tg["sent"][-1].startswith("Re-run FAILED")
