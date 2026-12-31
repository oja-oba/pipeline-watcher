import json

from conftest import FAKE_GITHUB_TOKEN, raw_log_text, read_log_lines
from research import decision_log


def detected_fields(**overrides):
    fields = dict(ci_conclusion="failure", ci_failure_reason=None, failing_job="test", failing_step="Run pytest -q",
                  error_signature="AssertionError: assert <num> == <num>", error_signature_hash="0123456789abcdef",
                  log_excerpt="E AssertionError", branch="main", commit_sha="1df8a58", trigger="push",
                  detection_error=None)
    fields.update(overrides)
    return fields


def write_detected(**overrides):
    return decision_log.write("detected", provider="github", repo="acme/shop-ci",
                              run_id=10000000001, job_id=20000000002, **detected_fields(**overrides))


def test_writes_one_valid_jsonl_line(isolated):
    record = write_detected()
    assert record is not None
    lines = read_log_lines(isolated)
    assert len(lines) == 1
    line = lines[0]
    assert line["schema_version"] == decision_log.SCHEMA_VERSION
    assert line["platform"] == "github_actions"
    assert line["episode_id"] == "github_actions:acme/shop-ci:10000000001"
    assert decision_log.validation_errors(line) == []


def test_unknown_fields_are_rejected_and_nothing_is_written(isolated):
    assert write_detected(full_log="the entire log") is None
    assert read_log_lines(isolated) == []


def test_bad_enum_is_rejected(isolated):
    assert write_detected(ci_conclusion="exploded") is None
    assert read_log_lines(isolated) == []


def test_secrets_never_reach_the_file(isolated):
    leaky = f"Run curl -H 'Authorization: Bearer {FAKE_GITHUB_TOKEN}'\npassword=hunter2222\n" + "x\n" * 40
    write_detected(log_excerpt=leaky, failing_step=f"deploy with {FAKE_GITHUB_TOKEN}")
    text = raw_log_text(isolated)
    assert FAKE_GITHUB_TOKEN not in text and "hunter2222" not in text
    excerpt = read_log_lines(isolated)[0]["log_excerpt"]
    assert excerpt.count("\n") <= 19 and len(excerpt) <= 2000


def test_append_only_and_monthly_files(isolated):
    write_detected()
    decision_log.write("annotated", provider="gitlab", repo="acme-group/shop-ci", run_id=1,
                       ts="2027-01-02T10:00:00Z", reason="flaky runner", refers_to="decided")
    write_detected()
    files = sorted(p.name for p in (isolated / "data").glob("*.jsonl"))
    assert files[-1] == "decisions-2027-01.jsonl" and len(files) == 2
    assert len(read_log_lines(isolated)) == 3


def test_writing_never_raises(isolated, monkeypatch):
    monkeypatch.setenv("DECISION_LOG_DIR", "/proc/definitely/not/writable")
    assert write_detected() is None  # logged as a warning, no exception


def test_schema_file_is_valid_json():
    schema = json.loads(decision_log.SCHEMA_PATH.read_text())
    assert decision_log.SCHEMA_VERSION in schema["properties"]["schema_version"]["enum"]


def test_old_1_0_0_records_stay_valid(isolated):
    record = write_detected()
    assert decision_log.validation_errors({**record, "schema_version": "1.0.0"}) == []
