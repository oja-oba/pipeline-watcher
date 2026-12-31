from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

import db
from agent import tools
from agent.loop import AgentResult
from conftest import read_log_lines
from inbox import worker
from research import outcome, summary
from timers import scheduler
from timers.recurrence import next_occurrence, to_iso

UTC = timezone.utc
CONTEXT = {"provider": "github", "repo": "acme/shop-ci", "run_id": 100, "branch": "main", "workflow": "ci",
           "workflow_id": 7, "url": "https://github.com/x", "title": "msg", "job_id": 5, "original_attempt": 1}


# ---------- recurrence ----------

def test_daily_rule_keeps_local_time_across_summer_time():
    assert next_occurrence("daily@08:00", datetime(2026, 12, 9, 20, tzinfo=UTC)) == datetime(2026, 12, 10, 8, tzinfo=UTC)
    assert next_occurrence("daily@08:00", datetime(2026, 7, 1, 6, tzinfo=UTC)) == datetime(2026, 7, 1, 7, tzinfo=UTC)


def test_every_rule_and_bad_rules():
    assert next_occurrence("every:30m", datetime(2026, 1, 1, tzinfo=UTC)) == datetime(2026, 1, 1, 0, 30, tzinfo=UTC)
    with pytest.raises(ValueError):
        next_occurrence("hourly", datetime(2026, 1, 1, tzinfo=UTC))


# ---------- scheduler ----------

def test_tick_turns_due_timers_into_events_once():
    now = datetime(2026, 12, 9, 12, tzinfo=UTC)
    db.add_timer("follow_up", "check_outcome", to_iso(now - timedelta(minutes=1)), {"a": 1})
    db.add_timer("follow_up", "check_outcome", to_iso(now + timedelta(hours=1)), {"b": 2})
    assert scheduler.tick(now) == 1
    assert scheduler.tick(now) == 0  # one-off timer is done
    events = db.claim_pending()
    assert len(events) == 1 and events[0]["kind"] == "timer" and events[0]["payload"]["data"] == {"a": 1}


def test_schedules_move_to_their_next_occurrence():
    now = datetime(2026, 12, 9, 8, 0, 5, tzinfo=UTC)
    db.add_timer("schedule", "daily_summary", "2026-12-09T08:00:00Z", {}, recurrence="daily@08:00")
    assert scheduler.tick(now) == 1
    assert db.list_timers()[0]["due_at"] == "2026-12-10T08:00:00Z"


def test_default_schedule_is_created_once():
    scheduler.ensure_default_schedules()
    scheduler.ensure_default_schedules()
    assert [t["purpose"] for t in db.list_timers()] == ["daily_summary"]


# ---------- outcome checks ----------

class FakeCI:
    def __init__(self, same, later=(), failing_after=1):
        self.same, self.later, self.failing_after = same, list(later), failing_after

    def get_run(self, repo, run_id):
        return self.same

    def later_runs(self, repo, branch, after_run_id, workflow_id=None):
        return self.later

    def failed_jobs(self, repo, run_id):
        return [{}] * self.failing_after


def run(run_id, conclusion, attempt=1, status="completed", completed_at="2026-12-09T12:30:00Z"):
    return {"run_id": run_id, "attempt": attempt, "status": status, "conclusion": conclusion, "completed_at": completed_at}


DATA = {**CONTEXT, "failing_jobs_before": 1, "failed_at": "2026-12-09T12:00:00Z", "attempt": 1}


@pytest.mark.parametrize("ci, expected", [
    (FakeCI(run(100, "failure")), {"status": "pending"}),
    (FakeCI(run(100, "failure"), [run(101, "cancelled")]), {"status": "pending"}),
    (FakeCI(run(100, "success", attempt=2)), {"result": "passed", "observed_run_id": 100}),
    (FakeCI(run(100, "failure"), [run(103, "failure"), run(101, "success")]), {"result": "passed", "observed_run_id": 101}),
    (FakeCI(run(100, "failure"), [run(101, "failure")], failing_after=1), {"result": "failed_again"}),
    (FakeCI(run(100, "failure"), [run(101, "failure")], failing_after=3), {"result": "worse", "failing_jobs_after": 3}),
])
def test_outcome_rules(monkeypatch, ci, expected):
    monkeypatch.setitem(outcome.PROVIDERS, "github", ci)
    res = outcome.check(DATA)
    assert {k: res.get(k) for k in expected} == expected


def test_passed_outcome_records_time_to_resolution(monkeypatch):
    monkeypatch.setitem(outcome.PROVIDERS, "github", FakeCI(run(100, "failure"), [run(101, "success")]))
    assert outcome.check(DATA)["seconds_to_resolution"] == 1800.0


def test_api_errors_mean_pending_not_a_result(monkeypatch):
    monkeypatch.setitem(outcome.PROVIDERS, "github", NS(get_run=lambda *a: 1 / 0))
    res = outcome.check(DATA)
    assert res["status"] == "pending" and "ZeroDivisionError" in res["error"]


def test_worker_writes_outcome_or_reschedules(isolated):
    worker.handle_outcome_check(DATA, checker=lambda d: {"status": "pending"})
    assert [t["purpose"] for t in db.list_timers()] == ["check_outcome"]
    assert db.list_timers()[0]["payload"]["attempt"] == 2
    assert read_log_lines(isolated) == []  # re-checks are not logged; only the result is

    worker.handle_outcome_check(DATA, checker=lambda d: {
        "status": "observed", "result": "passed", "observed_run_id": 101, "failing_jobs_before": 1,
        "failing_jobs_after": 0, "seconds_to_resolution": 60.0})
    record = read_log_lines(isolated)[-1]
    assert record["record_type"] == "outcome" and record["result"] == "passed"


def test_worker_gives_up_as_not_observed(isolated):
    last = worker.OUTCOME_GIVE_UP_HOURS * 60 // worker.OUTCOME_CHECK_MINUTES
    worker.handle_outcome_check({**DATA, "attempt": last}, checker=lambda d: {"status": "pending"})
    assert read_log_lines(isolated)[-1]["result"] == "not_observed"


def test_failure_schedules_one_logged_outcome_check(isolated):
    db.insert_event("github", "d1", "pipeline_failed", {**CONTEXT, "commit": "abc", "conclusion": "failure"})
    detector = lambda p: (5, {"ci_conclusion": "failure", "ci_failure_reason": None, "failing_job": "t",
                              "failing_step": None, "error_signature": None, "error_signature_hash": None,
                              "log_excerpt": None, "branch": "main", "commit_sha": "abc", "trigger": "push",
                              "detection_error": None}, 2)
    diag = {"failed": "t", "cause": "c", "category": "code_bug", "novelty": "unknown", "proposed_action": "fix",
            "action_detail": "d", "confidence": "high", "confidence_reason": "r"}
    worker.process_once(agent=lambda task: AgentResult(text="x", diagnosis=diag), detector=detector)
    timer = db.list_timers()[0]
    assert timer["purpose"] == "check_outcome" and timer["payload"]["failing_jobs_before"] == 2
    scheduled = [r for r in read_log_lines(isolated) if r["record_type"] == "scheduled"]
    assert len(scheduled) == 1 and scheduled[0]["set_by"] == "policy"


# ---------- agent follow-ups ----------

def test_set_follow_up_needs_an_episode_and_respects_limits(isolated):
    assert tools.set_follow_up(30, "x").startswith("ERROR")  # no episode in context
    token = tools.CURRENT_EPISODE.set(CONTEXT)
    try:
        assert tools.set_follow_up(1, "too soon").startswith("ERROR")
        for _ in range(3):
            assert "scheduled" in tools.set_follow_up(60, "check pytest 8.4 release")
        assert tools.set_follow_up(60, "fourth").startswith("ERROR")
    finally:
        tools.CURRENT_EPISODE.reset(token)
    records = read_log_lines(isolated)
    assert [r["attempt"] for r in records] == [1, 2, 3] and all(r["set_by"] == "agent" for r in records)


def test_agent_follow_up_event_runs_agent_with_context(isolated):
    seen = {}

    def agent(task):
        seen["task"], seen["episode"] = task, tools.CURRENT_EPISODE.get()
        return AgentResult(text="still failing", diagnosis=None)

    worker.handle_agent_follow_up({**CONTEXT, "note": "check the release", "attempt": 1}, agent)
    assert "check the release" in seen["task"] and seen["episode"]["run_id"] == 100
    assert tools.CURRENT_EPISODE.get() is None
    assert {r["record_type"] for r in read_log_lines(isolated)} == {"diagnosed", "proposed", "decided"}


# ---------- daily summary ----------

def test_summary_counts_from_the_log(isolated):
    from research import decision_log

    common = dict(provider="github", repo="r/r", run_id=1)
    decision_log.write("detected", **common, ci_conclusion="failure", ci_failure_reason=None, failing_job="t",
                       failing_step=None, error_signature="E x", error_signature_hash="0123456789abcdef",
                       log_excerpt=None, branch="main", commit_sha=None, trigger=None, detection_error=None)
    decision_log.write("proposed", **common, action="retry", action_detail=None, autonomy_mode="approval_required",
                       policy_rule="r", requires_approval=True, sent_at=None)
    text = summary.build()
    assert "Failures: 1 (github actions 1)" in text and "Waiting for your approval: 1" in text
    assert summary.build(records=[]).endswith("All quiet.")
