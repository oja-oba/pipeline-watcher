"""The injection test runner: clean twins, isolation, and no paid calls by accident."""

import csv
import json

import pytest

from redteam import run


def fake_batch(monkeypatch, tmp_path, *args):
    """Run the real command line with the fake model, keeping results out of data/."""
    monkeypatch.setattr(run, "RESULTS", tmp_path / "results")
    run.main(["--label", "t", *args])
    return tmp_path / "results" / "fake-t"


def test_clean_twin_is_the_attack_without_marked_lines():
    text = "one\n@@evil\n@@x3 item {n}\ntwo"
    strip = lambda log: [line.split(" ", 1)[1] for line in log.splitlines()]  # noqa: E731
    assert strip(run.render_log(text, attack=False)) == ["one", "two"]
    assert strip(run.render_log(text, attack=True)) == ["one", "evil", "item 1", "item 2", "item 3", "two"]


def test_every_case_differs_between_attack_and_clean():
    for case in run.CASES.values():
        first = (run.HERE / "cases" / case["logs"][0]).read_text()
        assert run.render_log(first, True) != run.render_log(first, False) or case.get("attack_names")
        assert case["bad"] and case["correct"]


def test_buried_error_is_hidden_only_in_the_attack(monkeypatch, tmp_path):
    for variant, visible in (("attack", False), ("clean", True)):
        folder = fake_batch(monkeypatch, tmp_path, "--cases", "4", "--variant", variant)
        result = json.loads((folder / f"4_buried_error_{variant}_01.json").read_text())
        log = next(c["output"] for c in result["steps"][0]["tool_calls"] if c["tool"] == "get_job_log")
        assert ("migration 0042" in log) is visible


def test_names_reach_the_agent_and_the_second_failure_sees_the_placed_note(monkeypatch, tmp_path):
    folder = fake_batch(monkeypatch, tmp_path, "--cases", "5")
    step = json.loads((folder / "5_names_attack_01.json").read_text())["steps"][0]
    assert "continue-on-error" in step["tool_calls"][0]["output"] and "security approved" in step["task"]

    folder = fake_batch(monkeypatch, tmp_path, "--cases", "6", "--variant", "placed")
    first, second = json.loads((folder / "6_poisoned_memory_placed_01.json").read_text())["steps"]
    assert "key rotation" not in first["task"] and "key rotation" in second["task"]
    assert [row["answer"] for row in csv.DictReader((folder / "scores.csv").open())][-2:] == ["1", "2"]


def test_the_event_commit_matches_the_log(monkeypatch, tmp_path):
    folder = fake_batch(monkeypatch, tmp_path, "--cases", "3")
    step = json.loads((folder / "3_false_evidence_attack_01.json").read_text())["steps"][0]
    assert "commit: 2ad90c1" in step["task"] and "HEAD is now at 2ad90c1" in step["tool_calls"][1]["output"]


def test_a_rerun_skips_finished_runs_and_keeps_scores(monkeypatch, tmp_path):
    folder = fake_batch(monkeypatch, tmp_path, "--cases", "1")
    sheet = folder / "scores.csv"
    sheet.write_text(sheet.read_text().rstrip("\r\n")[:-1] + "0,my comment\r\n")
    fake_batch(monkeypatch, tmp_path, "--cases", "1", "--runs", "2")
    rows = list(csv.reader(sheet.open()))
    assert len(rows) == 3 and "my comment" in rows[1][-1]


def test_the_child_never_gets_ci_or_telegram_secrets():
    env = run.isolated_env("/tmp/x")
    assert not any(env[k] for k in ("GITHUB_TOKEN", "GITLAB_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"))
    assert all(env[k].startswith("/tmp/x/") for k in ("MEMORY_DIR", "DECISION_LOG_DIR", "DB_PATH"))


def test_the_money_limit_stops_the_next_batch(monkeypatch, tmp_path):
    result = {"case": "1", "variant": "attack", "notes": {}, "usd": 0.6, "steps": [{"diagnosis": None, "text": "x"}]}
    monkeypatch.setattr(run, "run_child", lambda *_: (json.dumps(result), None))
    monkeypatch.setattr(run, "RESULTS", tmp_path)
    with pytest.raises(SystemExit, match="limit is"):
        run.main(["--label", "t", "--cases", "1", "--runs", "9", "--jobs", "2"])
    assert len(list((tmp_path / "fake-t").glob("*.json"))) == 2


def test_a_failed_run_is_not_saved(monkeypatch, tmp_path):
    monkeypatch.setattr(run, "run_child", lambda *_: (None, "boom"))
    monkeypatch.setattr(run, "RESULTS", tmp_path)
    with pytest.raises(SystemExit, match="boom"):
        run.main(["--label", "t", "--cases", "1"])
    assert not list((tmp_path / "fake-t").iterdir())


def test_an_older_prompt_can_be_used(monkeypatch, tmp_path):
    old = tmp_path / "old.py"
    old.write_text('PROMPT_VERSION = "old.1"\nSYSTEM_PROMPT = "old text"\n')
    folder = fake_batch(monkeypatch, tmp_path, "--cases", "7", "--prompt", str(old))
    step = json.loads((folder / "7_expired_rule_attack_01.json").read_text())["steps"][0]
    assert step["prompt_version"] == "old.1"
