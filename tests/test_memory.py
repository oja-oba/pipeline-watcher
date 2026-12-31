"""Stage 3: signature memory (layer 1) and file memory (layer 2)."""

import json

import pytest

from agent import memory_files, tools
from agent.loop import AgentResult
from agent.tools import CURRENT_EPISODE
from conftest import FAKE_GITHUB_TOKEN, raw_log_text, read_log_lines
import db
from inbox import worker
from research import decision_log, memory

REPO = "acme/shop-ci"
SIG, HASH = "E AssertionError: assert <num> == <num>", "c6bad5bc0f25125a"


def detected(run_id, ts, repo=REPO, sig_hash=HASH):
    return {"record_type": "detected", "episode_id": f"github_actions:{repo}:{run_id}", "repo": repo,
            "run_id": run_id, "ts": ts, "error_signature_hash": sig_hash}


def step(run_id, ts, kind, **fields):
    return {"record_type": kind, "episode_id": f"github_actions:{REPO}:{run_id}", "repo": REPO,
            "run_id": run_id, "ts": ts, **fields}


# ---------- layer 1: signature memory ----------

def test_first_time_is_new():
    assert memory.lookup(REPO, SIG, HASH, "github_actions:x:1", records=[])["novelty"] == "new"


def test_same_signature_same_repo_is_known_with_history():
    records = [
        detected(1, "2026-12-06T10:00:00Z"),
        step(1, "2026-12-06T10:00:05Z", "diagnosed", category="code_bug"),
        step(1, "2026-12-06T10:00:05Z", "proposed", action="fix"),
        step(1, "2026-12-06T10:20:00Z", "outcome", result="passed"),
        detected(2, "2026-12-09T20:41:45Z"),
    ]
    mem = memory.lookup(REPO, SIG, HASH, f"github_actions:{REPO}:3", records=records)
    assert mem["novelty"] == "known" and mem["prior_episodes"] == 2
    assert mem["first_seen"] == "2026-12-06T10:00:00Z"
    assert mem["matched_episodes"] == [f"github_actions:{REPO}:2", f"github_actions:{REPO}:1"]  # newest first
    assert "seen 2 time(s) before" in mem["history"]
    assert "diagnosed code_bug, proposed fix, next run passed" in mem["history"]
    assert "run 2" in mem["history"] and "next run not checked" in mem["history"]


def test_never_matches_itself_or_other_repos():
    records = [detected(5, "2026-12-09T10:00:00Z"), detected(6, "2026-12-09T11:00:00Z", repo="someone/else")]
    assert memory.lookup(REPO, SIG, HASH, f"github_actions:{REPO}:5", records=records)["novelty"] == "new"


def test_generic_or_missing_signature_is_unknown():
    records = [detected(1, "2026-12-06T10:00:00Z")]
    assert memory.lookup(REPO, "##[error]Process completed with exit code <num>.", HASH, "e", records)["novelty"] == "unknown"
    assert memory.lookup(REPO, None, None, "e", records)["novelty"] == "unknown"


def test_history_is_capped():
    records = [detected(i, f"2026-12-0{1 + i % 8}T10:00:{i:02d}Z") for i in range(1, 30)]
    mem = memory.lookup(REPO, SIG, HASH, "new-episode", records=records)
    assert len(mem["matched_episodes"]) == memory.MAX_EPISODES
    assert len(mem["history"]) <= memory.HISTORY_CHARS


def test_a_broken_log_never_breaks_the_watcher(isolated):
    (isolated / "data").mkdir(parents=True, exist_ok=True)
    (isolated / "data" / "decisions-2026-12.jsonl").write_text("{not json\n")
    assert memory.lookup(REPO, SIG, HASH, "e")["novelty"] == "unknown"


# ---------- layer 2: file memory ----------

def test_ensure_creates_the_folder_and_starter_files(isolated):
    base = memory_files.ensure()
    for name in ("instructions.md", "index.md", "reported.md"):
        assert (base / name).exists()
    assert (base / "notes").is_dir() and (base / "progress").is_dir()
    assert "--- memory/instructions.md ---" in memory_files.startup_context()


@pytest.mark.parametrize("bad", ["instructions.md", "index.md", "../secrets.md", "notes/../../x.md",
                                 "notes/Flaky.md", "notes/a b.md", "/etc/passwd", "other/x.md", "notes/x.txt"])
def test_writes_are_fenced(isolated, bad):
    assert memory_files.write_note(bad, "x", "x")["ok"] is False


@pytest.mark.parametrize("bad", ["../.env", "notes/../../.env", "/etc/hosts", "data/decisions.jsonl"])
def test_reads_are_fenced(isolated, bad):
    assert memory_files.read_note(bad).startswith("ERROR:")


def test_write_redacts_updates_index_and_appends(isolated):
    res = memory_files.write_note("notes/flaky-tests.md", f"test_x flaky. token {FAKE_GITHUB_TOKEN}",
                                  "test_x is flaky on GitHub")
    assert res["ok"] and res["note_path"] == "notes/flaky-tests.md"
    text = memory_files.read_note("notes/flaky-tests.md")
    assert FAKE_GITHUB_TOKEN not in text and "[REDACTED" in text
    memory_files.write_note("notes/flaky-tests.md", "Seen again on run 9.", "test_x is flaky (2 runs)", mode="append")
    assert "Seen again" in memory_files.read_note("notes/flaky-tests.md")
    index = memory_files.read_note("index.md")
    assert index.count("notes/flaky-tests.md") == 1 and "(2 runs)" in index


def test_write_limit_per_failure(isolated):
    for i in range(memory_files.WRITES_PER_EPISODE):
        assert memory_files.write_note(f"notes/n{i}.md", "x", "x", episode_id="ep-limit")["ok"]
    assert memory_files.write_note("notes/extra.md", "x", "x", episode_id="ep-limit")["ok"] is False


def test_write_note_tool_logs_a_remembered_record(isolated):
    token = CURRENT_EPISODE.set({"provider": "github", "repo": REPO, "run_id": 77, "job_id": 1})
    try:
        out, is_error = tools.run_tool("write_note", {"path": "notes/repo.md", "content": "Uses pytest.",
                                                      "summary": "shop-ci basics"})
    finally:
        CURRENT_EPISODE.reset(token)
    assert not is_error
    rec = read_log_lines(isolated)[-1]
    assert rec["record_type"] == "remembered" and rec["note_path"] == "notes/repo.md"
    assert rec["schema_version"] == decision_log.SCHEMA_VERSION and decision_log.validation_errors(rec) == []


def test_note_tools_hidden_when_memory_is_off(monkeypatch):
    names = {t["name"] for t in tools.active_tool_schemas()}
    assert {"read_note", "write_note"} <= names
    monkeypatch.setenv("MEMORY_ENABLED", "false")
    names = {t["name"] for t in tools.active_tool_schemas()}
    assert not names & {"read_note", "write_note"}


# ---------- the worker, end to end ----------

PAYLOAD = {"provider": "github", "repo": REPO, "workflow": "ci", "branch": "main", "commit": "abc1234",
           "title": "update cart total", "conclusion": "failure", "trigger": "push", "url": "https://github.com/x"}


def detector(payload):
    return 456, {"ci_conclusion": "failure", "ci_failure_reason": None, "failing_job": "test",
                 "failing_step": "Run pytest -q", "error_signature": SIG, "error_signature_hash": HASH,
                 "log_excerpt": "E AssertionError", "branch": "main", "commit_sha": "abc1234",
                 "trigger": "push", "detection_error": None}, 1


DIAG = {"failed": "test", "cause": "c", "category": "flaky_or_timing", "proposed_action": "retry",
        "action_detail": "re-run", "confidence": "medium", "confidence_reason": "r"}


def run_failure(run_id, tasks):
    db.insert_event("github", f"d{run_id}", "pipeline_failed", {**PAYLOAD, "run_id": run_id})

    def agent(task):
        tasks.append(task)
        return AgentResult(text="report", diagnosis=DIAG)

    worker.process_once(agent=agent, detector=detector)


def test_second_failure_is_known_and_the_agent_sees_its_history(isolated):
    tasks = []
    run_failure(1, tasks)
    run_failure(2, tasks)
    det = [r for r in read_log_lines(isolated) if r["record_type"] == "detected"]
    assert [d["novelty"] for d in det] == ["new", "known"]
    assert det[1]["prior_episodes"] == 1 and det[1]["matched_episodes"] == [f"github_actions:{REPO}:1"]
    diag = [r for r in read_log_lines(isolated) if r["record_type"] == "diagnosed"]
    assert [d["novelty"] for d in diag] == ["new", "known"] and all(d["memory_shown"] for d in diag)
    assert "MEMORY" in tasks[1] and "seen 1 time(s) before" in tasks[1] and "proposed retry" in tasks[1]
    assert "No earlier failure" in tasks[0]
    assert all(decision_log.validation_errors(r) == [] for r in read_log_lines(isolated))


def test_memory_off_hides_it_but_still_records_novelty(isolated, monkeypatch):
    monkeypatch.setenv("MEMORY_ENABLED", "false")
    tasks = []
    run_failure(1, tasks)
    run_failure(2, tasks)
    assert all("MEMORY" not in t for t in tasks)
    recs = read_log_lines(isolated)
    assert [r["novelty"] for r in recs if r["record_type"] == "detected"] == ["new", "known"]
    assert all(r["memory_shown"] is False for r in recs if r["record_type"] == "diagnosed")


def test_old_records_still_valid():
    old = {"schema_version": "1.1.0", "record_id": "6f1c1a52-6b8e-4c3e-9a40-2a7c1b6f0e11",
           "episode_id": "github_actions:a/b:1", "record_type": "scheduled", "ts": "2026-12-09T20:41:51Z",
           "platform": "github_actions", "repo": "a/b", "run_id": 1, "job_id": None, "watcher_version": "0.3.0",
           "purpose": "check_outcome", "due_at": "2026-12-09T20:43:51Z", "set_by": "policy", "note": None,
           "attempt": 1}
    assert decision_log.validation_errors(old) == []
