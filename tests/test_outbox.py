"""Stage 4: every failure is queued, delivered to Telegram with retries, and logged as 'notified'."""

from datetime import datetime, timedelta, timezone

import pytest

import db
from agent import memory_files
from agent.loop import AgentResult
from conftest import FAKE_GITHUB_TOKEN, read_log_lines
from inbox import worker
from outbox import dispatcher, telegram
from research import decision_log

# An hour ahead of the real clock, so every message queued during the run is due. A fixed
# clock time broke these tests on any machine whose clock was already past it.
NOW = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=1)
REPO = "acme/shop-ci"
PAYLOAD = {"provider": "github", "repo": REPO, "run_id": 101, "workflow": "ci", "branch": "main",
           "commit": "abc1234", "title": "update cart total", "conclusion": "failure", "trigger": "push",
           "url": "https://github.com/acme/shop-ci/actions/runs/101"}
DIAG = {"failed": "test", "cause": "c", "category": "code_bug", "proposed_action": "fix",
        "action_detail": "fix total()", "confidence": "high", "confidence_reason": "assertion"}


class FakeTelegram:
    def __init__(self, fail_with=None):
        self.sent, self.fail_with = [], list(fail_with or [])

    def __call__(self, text, buttons=None):
        if self.fail_with:
            raise self.fail_with.pop(0)
        self.sent.append(text)
        self.buttons = buttons
        return 1000 + len(self.sent)


def always_on():
    return True


def test_alert_is_queued_once_per_failure(isolated):
    assert dispatcher.queue_alert(PAYLOAD, "FAILED: test\nCAUSE: c", DIAG) is not None
    assert dispatcher.queue_alert(PAYLOAD, "again", DIAG) is None  # same episode: no second message
    rows = db.list_outbox()
    assert len(rows) == 1 and rows[0]["status"] == "pending"
    assert rows[0]["text"].startswith(f"CI FAILED: {REPO}") and PAYLOAD["url"] in rows[0]["text"]


def test_message_text_is_redacted(isolated):
    dispatcher.queue_alert(PAYLOAD, f"CAUSE: token {FAKE_GITHUB_TOKEN} leaked in log", DIAG)
    assert FAKE_GITHUB_TOKEN not in db.list_outbox()[0]["text"]


def test_delivery_writes_notified_and_reported(isolated):
    dispatcher.queue_alert(PAYLOAD, "FAILED: test", DIAG)
    fake = FakeTelegram()
    assert dispatcher.tick(NOW, sender=fake, configured=always_on) == 1
    assert len(fake.sent) == 1
    row = db.list_outbox()[0]
    assert row["status"] == "sent" and row["message_id"] == 1001 and row["attempts"] == 1
    rec = read_log_lines(isolated)[-1]
    assert rec["record_type"] == "notified" and rec["delivered"] is True and rec["attempts"] == 1
    assert rec["sent_at"] == NOW.isoformat(timespec="seconds") and decision_log.validation_errors(rec) == []
    assert f"{REPO} run 101: code_bug, proposed fix" in memory_files.read_note("reported.md")
    assert dispatcher.tick(NOW, sender=fake, configured=always_on) == 0  # nothing sent twice


def test_retries_with_backoff_then_succeeds(isolated):
    dispatcher.queue_alert(PAYLOAD, "FAILED: test", DIAG)
    fake = FakeTelegram(fail_with=[telegram.TelegramError("network error: URLError")])
    assert dispatcher.tick(NOW, sender=fake, configured=always_on) == 0
    row = db.list_outbox()[0]
    assert row["status"] == "pending" and row["attempts"] == 1
    assert dispatcher.tick(NOW + timedelta(seconds=30), sender=fake, configured=always_on) == 0  # not due yet
    assert dispatcher.tick(NOW + timedelta(seconds=61), sender=fake, configured=always_on) == 1
    rec = read_log_lines(isolated)[-1]
    assert rec["delivered"] is True and rec["attempts"] == 2


def test_gives_up_after_max_attempts_and_logs_it(isolated):
    dispatcher.queue_alert(PAYLOAD, "FAILED: test", DIAG)
    fake = FakeTelegram(fail_with=[telegram.TelegramError("Telegram HTTP 502")] * dispatcher.MAX_ATTEMPTS)
    t = NOW
    for _ in range(dispatcher.MAX_ATTEMPTS):
        dispatcher.tick(t, sender=fake, configured=always_on)
        t += timedelta(hours=2)
    row = db.list_outbox()[0]
    assert row["status"] == "failed" and row["attempts"] == dispatcher.MAX_ATTEMPTS
    rec = read_log_lines(isolated)[-1]
    assert rec["record_type"] == "notified" and rec["delivered"] is False and rec["sent_at"] is None
    assert decision_log.validation_errors(rec) == []


def test_bad_token_is_not_retried(isolated):
    dispatcher.queue_alert(PAYLOAD, "FAILED: test", DIAG)
    fake = FakeTelegram(fail_with=[telegram.TelegramError("Telegram HTTP 401: Unauthorized", retry=False)])
    dispatcher.tick(NOW, sender=fake, configured=always_on)
    assert db.list_outbox()[0]["status"] == "failed"


def test_unconfigured_telegram_keeps_messages_waiting(isolated):
    dispatcher.queue_alert(PAYLOAD, "FAILED: test", DIAG)
    assert dispatcher.tick(NOW, sender=FakeTelegram(), configured=lambda: False) == 0
    assert db.list_outbox()[0]["status"] == "pending"


def test_summary_is_sent_but_not_logged_as_an_episode(isolated):
    dispatcher.queue_summary("Daily summary\nAll quiet.", "timer-1-2026-12-18T08:00:00Z")
    dispatcher.queue_summary("Daily summary\nAll quiet.", "timer-1-2026-12-18T08:00:00Z")
    fake = FakeTelegram()
    assert dispatcher.tick(NOW, sender=fake, configured=always_on) == 1
    assert read_log_lines(isolated) == []


def test_worker_queues_every_failure(isolated):
    """Decision 9 Dec: every failure notifies, even a known flaky one with a retry proposal."""
    flaky = {**DIAG, "category": "flaky_or_timing", "proposed_action": "retry"}

    def detector(payload):
        return 7, {"ci_conclusion": "failure", "ci_failure_reason": None, "failing_job": "test",
                   "failing_step": "Run pytest -q", "error_signature": "E Failed: TimeoutError <num>s",
                   "error_signature_hash": "0123456789abcdef", "log_excerpt": "E Failed", "branch": "main",
                   "commit_sha": "abc1234", "trigger": "push", "detection_error": None}, 1

    for run_id in (201, 202):
        db.insert_event("github", f"d{run_id}", "pipeline_failed", {**PAYLOAD, "run_id": run_id})
        worker.process_once(agent=lambda task: AgentResult(text="FAILED: flaky", diagnosis=flaky), detector=detector)
    detected = [r for r in read_log_lines(isolated) if r["record_type"] == "detected"]
    assert [d["novelty"] for d in detected] == ["new", "known"]
    assert len(db.list_outbox()) == 2  # the known one is still sent


def test_telegram_send_without_config_fails_cleanly(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    with pytest.raises(telegram.TelegramError) as err:
        telegram.send("hi")
    assert err.value.retry is False


def test_agent_crash_still_notifies(isolated):
    """16:07 on 18 Dec: the Claude API was unreachable and the failure was never sent. Never again."""
    def broken_agent(task):
        raise ConnectionError("Connection error.")

    def detector(payload):
        return 7, {"ci_conclusion": "failure", "ci_failure_reason": None, "failing_job": "test",
                   "failing_step": "Run pytest -q", "error_signature": "E AssertionError: assert <num> == <num>",
                   "error_signature_hash": "c6bad5bc0f25125a", "log_excerpt": "E AssertionError", "branch": "main",
                   "commit_sha": "abc1234", "trigger": "push", "detection_error": None}, 1

    db.insert_event("github", "d301", "pipeline_failed", {**PAYLOAD, "run_id": 301})
    worker.process_once(agent=broken_agent, detector=detector)
    recs = read_log_lines(isolated)
    diag = next(r for r in recs if r["record_type"] == "diagnosed")
    prop = next(r for r in recs if r["record_type"] == "proposed")
    assert diag["diagnosis_source"] == "agent_error" and prop["action"] == "escalate"
    assert prop["policy_rule"] == "fallback.agent_error"
    assert all(decision_log.validation_errors(r) == [] for r in recs)
    rows = db.list_outbox()
    assert len(rows) == 1 and "DIAGNOSIS FAILED" in rows[0]["text"] and "ConnectionError" in rows[0]["text"]


def test_real_diagnosis_after_a_failed_one_is_sent(isolated):
    """18 Dec: the 'DIAGNOSIS FAILED' alert blocked the real diagnosis for the same run."""
    assert dispatcher.queue_alert(PAYLOAD, "DIAGNOSIS FAILED: ...", None) is not None
    assert dispatcher.queue_alert(PAYLOAD, "FAILED: test", DIAG) is not None
    assert dispatcher.queue_alert(PAYLOAD, "FAILED: test (redelivered)", DIAG) is None
    assert len(db.list_outbox()) == 2


def test_worker_refuses_python_outside_a_venv(monkeypatch):
    import sys
    monkeypatch.setattr(sys, "prefix", sys.base_prefix)
    monkeypatch.delenv("WATCHER_ALLOW_SYSTEM_PYTHON", raising=False)
    with pytest.raises(SystemExit):
        worker.check_python()
    monkeypatch.setenv("WATCHER_ALLOW_SYSTEM_PYTHON", "1")
    worker.check_python()


def test_failed_rerun_gets_its_own_alert(isolated):
    """18 Dec: an approved re-run failed again (attempt 2 of the same run) and no alert was sent."""
    assert dispatcher.queue_alert(PAYLOAD, "FAILED: flaky", DIAG) is not None
    assert dispatcher.queue_alert({**PAYLOAD, "run_attempt": 2}, "FAILED: flaky again", DIAG) is not None
    assert dispatcher.queue_alert({**PAYLOAD, "run_attempt": 2}, "redelivered", DIAG) is None
    texts = [r["text"] for r in db.list_outbox()]
    assert any("attempt 2, after a re-run" in t for t in texts)
