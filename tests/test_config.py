"""Stage 7: watcher.yaml settings, their checks, and how they sit under the environment."""

import os
from pathlib import Path

import pytest

import config
from agent import policy

EXAMPLE = Path(__file__).parents[1] / "watcher.example.yaml"


def test_example_file_is_valid_and_matches_the_defaults():
    env, autonomy = config.parse(EXAMPLE.read_text())
    assert env["ALLOWED_REPOS"] == "acme/shop-ci"
    assert env["MEMORY_ENABLED"] == "true"
    assert env["CI_PROXY_PORT"] == "8001"
    defaults = {action: mode for action, (mode, _rule) in policy.DEFAULT_POLICY.items()}
    assert autonomy == defaults


def test_lists_numbers_and_booleans_become_env_text():
    env, _ = config.parse("repos:\n  github: [a/one, b/two]\ntimings:\n  outcome_check_minutes: 2\n"
                          "memory:\n  enabled: false\n")
    assert env == {"ALLOWED_REPOS": "a/one,b/two", "OUTCOME_CHECK_MINUTES": "2", "MEMORY_ENABLED": "false"}


@pytest.mark.parametrize("text, words", [
    ("telegram_bot_token: x\n", "secrets do not belong"),
    ("anthropic:\n  api_key: x\n", "secrets do not belong"),
    ("repo: a/b\n", "unknown setting"),
    ("timings:\n  outcome_check_minutes: soon\n", "number above 0"),
    ("memory:\n  enabled: maybe\n", "true or false"),
    ("autonomy:\n  retry: autonomous\n", "not allowed"),
    ("autonomy:\n  deploy: approval_required\n", "unknown action"),
    ("repos: [\n", "not valid YAML"),
])
def test_mistakes_are_named(text, words):
    with pytest.raises(config.ConfigError, match=words):
        config.parse(text)


def test_all_mistakes_are_listed_at_once():
    with pytest.raises(config.ConfigError) as exc:
        config.parse("repo: a/b\nmemory:\n  enabled: maybe\n")
    assert str(exc.value).count("\n") == 1


def test_environment_wins_over_the_file(tmp_path, monkeypatch):
    path = tmp_path / "watcher.yaml"
    path.write_text("repos:\n  github: [from/file]\ntimezone: Asia/Tokyo\n")
    monkeypatch.setenv("WATCHER_CONFIG", str(path))
    monkeypatch.setenv("ALLOWED_REPOS", "from/env")
    monkeypatch.delenv("WATCHER_TIMEZONE", raising=False)
    try:
        config.load()
        assert os.environ["ALLOWED_REPOS"] == "from/env"
        assert os.environ["WATCHER_TIMEZONE"] == "Asia/Tokyo"
    finally:
        os.environ.pop("WATCHER_TIMEZONE", None)  # load() sets it outside monkeypatch


def test_missing_file_is_fine_unless_named(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("WATCHER_CONFIG", raising=False)
    assert config.load() == {}
    monkeypatch.setenv("WATCHER_CONFIG", str(tmp_path / "nope.yaml"))
    with pytest.raises(config.ConfigError, match="does not exist"):
        config.load()


def test_autonomy_choice_is_used_and_logged_as_its_rule(tmp_path, monkeypatch):
    path = tmp_path / "watcher.yaml"
    path.write_text("autonomy:\n  retry: notify_only\n")
    monkeypatch.setenv("WATCHER_CONFIG", str(path))
    config.load()
    try:
        assert policy.decide_mode("retry") == ("notify_only", "watcher.yaml.retry")
        assert policy.decide_mode("fix") == ("approval_required", "default.fix_needs_human")
    finally:
        monkeypatch.setenv("WATCHER_CONFIG", "none")
        config.load()
    assert policy.decide_mode("retry") == ("approval_required", "default.retry_needs_approval")


def test_load_or_exit_stops_with_the_message(tmp_path, monkeypatch):
    path = tmp_path / "watcher.yaml"
    path.write_text("telegram_chat_id: 1\n")
    monkeypatch.setenv("WATCHER_CONFIG", str(path))
    with pytest.raises(SystemExit, match="will not start"):
        config.load_or_exit()


def test_env_example_holds_only_secrets():
    """Anything in .env wins over watcher.yaml, so .env.example must not set a watcher.yaml setting."""
    example = Path(__file__).parents[1] / ".env.example"
    names = {line.split("=", 1)[0].strip() for line in example.read_text().splitlines()
             if "=" in line and not line.lstrip().startswith("#")}
    assert names.isdisjoint(config.SETTINGS.values()), names & set(config.SETTINGS.values())


def test_an_empty_environment_value_does_not_hide_the_file(tmp_path, monkeypatch):
    path = tmp_path / "watcher.yaml"
    path.write_text("repos:\n  github: [from/file]\n")
    monkeypatch.setenv("WATCHER_CONFIG", str(path))
    monkeypatch.setenv("ALLOWED_REPOS", "")
    config.load()
    assert os.environ["ALLOWED_REPOS"] == "from/file"
