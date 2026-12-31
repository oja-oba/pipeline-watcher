from types import SimpleNamespace as NS

from agent.loop import AgentResult, run_agent
from conftest import FAKE_GITHUB_TOKEN, raw_log_text, read_log_lines
import db
from research import decision_log
from inbox import worker

PAYLOAD = {"provider": "github", "repo": "acme/shop-ci", "run_id": 123, "workflow": "ci",
           "branch": "main", "commit": "abc1234", "title": "Smoke test", "conclusion": "failure",
           "trigger": "push", "url": "https://github.com/x"}


def fake_detector(payload):
    return 456, {"ci_conclusion": "failure", "ci_failure_reason": None, "failing_job": "test",
                 "failing_step": "Run pytest -q", "error_signature": "E AssertionError",
                 "error_signature_hash": "0123456789abcdef", "log_excerpt": f"token {FAKE_GITHUB_TOKEN}",
                 "branch": "main", "commit_sha": "abc1234", "trigger": "push", "detection_error": None}, 1


def diagnosis(action="fix"):
    return {"failed": "test", "cause": "Discount applied as a flat amount", "category": "code_bug",
            "proposed_action": action, "action_detail": "Use a percentage in total()",
            "confidence": "high", "confidence_reason": "assertion is explicit"}


def run_with(result):
    db.insert_event("github", "d1", "pipeline_failed", PAYLOAD)
    assert worker.process_once(agent=lambda task: result, detector=fake_detector) == 1


def test_fix_needs_approval_writes_three_records(isolated):
    run_with(AgentResult(text="report", diagnosis=diagnosis("fix"), turns=3, tool_calls=2, input_tokens=10))
    records = read_log_lines(isolated)
    assert [r["record_type"] for r in records] == ["detected", "diagnosed", "proposed", "scheduled"]
    assert len({r["episode_id"] for r in records}) == 1
    diagnosed, proposed = records[1], records[2]
    assert diagnosed["category"] == "code_bug" and diagnosed["diagnosis_source"] == "report_tool"
    assert proposed["autonomy_mode"] == "approval_required" and proposed["requires_approval"] is True
    assert proposed["sent_at"] is None
    assert FAKE_GITHUB_TOKEN not in raw_log_text(isolated)


def test_ignore_is_autonomous_and_decided_by_policy(isolated):
    run_with(AgentResult(text="report", diagnosis=diagnosis("ignore")))
    records = read_log_lines(isolated)
    assert [r["record_type"] for r in records] == ["detected", "diagnosed", "proposed", "decided", "scheduled"]
    assert records[2]["autonomy_mode"] == "autonomous"
    assert records[3]["decision"] == "not_required" and records[3]["decided_by"] == "policy"


def test_missing_report_escalates_honestly(isolated):
    run_with(AgentResult(text="I could not read the log", diagnosis=None))
    records = read_log_lines(isolated)
    assert records[1]["diagnosis_source"] == "missing" and records[1]["category"] == "unknown"
    assert records[2]["action"] == "escalate" and records[2]["policy_rule"] == "fallback.no_structured_diagnosis"


def test_agent_crash_is_logged_and_escalated(isolated):
    """Since Stage 4 a crashed agent still produces a full episode, so the failure still notifies."""
    db.insert_event("github", "d2", "pipeline_failed", PAYLOAD)
    worker.process_once(agent=lambda task: 1 / 0, detector=fake_detector)
    recs = read_log_lines(isolated)
    assert [r["record_type"] for r in recs][:3] == ["detected", "diagnosed", "proposed"]
    assert recs[1]["diagnosis_source"] == "agent_error" and recs[2]["action"] == "escalate"


def test_loop_stops_at_report_diagnosis_and_counts_usage():
    calls = []

    class Messages:
        def create(self, **kw):
            calls.append(kw)
            usage = NS(input_tokens=100, output_tokens=20)
            if len(calls) == 1:
                return NS(stop_reason="tool_use", usage=usage, content=[
                    NS(type="tool_use", id="t1", name="read_log", input={"path": "failed_test.log"})])
            return NS(stop_reason="tool_use", usage=usage, content=[
                NS(type="tool_use", id="t2", name="report_diagnosis", input=diagnosis("retry"))])

    result = run_agent("go", client=NS(messages=Messages()), verbose=False)
    assert len(calls) == 2  # no third call after report_diagnosis
    assert result.diagnosis["proposed_action"] == "retry"
    assert result.turns == 2 and result.tool_calls == 1 and result.tool_errors == 0
    assert result.tool_sequence == ["read_log", "report_diagnosis"]
    assert result.input_tokens == 200 and "PROPOSED: retry" in result.text


def test_diagnosed_records_how_the_decision_was_made(isolated):
    run_with(AgentResult(text="report", diagnosis=diagnosis("fix"), turns=3, tool_calls=2,
                         tool_sequence=["list_failed_jobs", "get_job_log", "report_diagnosis"]))
    diagnosed = read_log_lines(isolated)[1]
    assert diagnosed["confidence_reason"] == "assertion is explicit"
    assert diagnosed["tool_sequence"] == ["list_failed_jobs", "get_job_log", "report_diagnosis"]
    assert diagnosed["schema_version"] == decision_log.SCHEMA_VERSION


def test_missing_report_still_logs_the_steps(isolated):
    run_with(AgentResult(text="gave up", diagnosis=None, tool_sequence=["get_job_log"]))
    diagnosed = read_log_lines(isolated)[1]
    assert diagnosed["confidence_reason"] is None and diagnosed["tool_sequence"] == ["get_job_log"]
