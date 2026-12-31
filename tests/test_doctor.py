"""Stage 7: python -m watcher doctor checks a setup without printing secrets or changing anything."""

import io
import urllib.error

import pytest

from watcher import __main__ as doctor_cli
from ci import proxy_client
from outbox import telegram

SECRET = "s3cret-value-that-must-not-print"


@pytest.fixture
def good_env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)            # no .env or watcher.yaml here
    monkeypatch.setattr(doctor_cli, "load_dotenv", lambda: None)
    for name in ("ANTHROPIC_API_KEY", "TELEGRAM_BOT_TOKEN", "GITHUB_WEBHOOK_SECRET"):
        monkeypatch.setenv(name, SECRET)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setenv("ALLOWED_REPOS", "acme/shop-ci")
    monkeypatch.delenv("ALLOWED_GITLAB_PROJECTS", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    monkeypatch.setattr(doctor_cli, "check_anthropic", lambda doc: doc.report(doctor_cli.PASS, "Anthropic"))
    monkeypatch.setattr(doctor_cli, "check_handler", lambda doc: None)
    monkeypatch.setenv("WATCHER_ALLOW_SYSTEM_PYTHON", "1")
    calls = {"proxy": [], "sent": []}
    monkeypatch.setattr(proxy_client, "request", lambda *a, **k: calls["proxy"].append((a, k)) or b"{}")
    monkeypatch.setattr(telegram, "_call", lambda method, payload, timeout=15: {})
    monkeypatch.setattr(telegram, "send", lambda text, *a, **k: calls["sent"].append(text) or 7)
    return calls


def test_all_good_sends_one_test_message(good_env, capsys):
    assert doctor_cli.main(["watcher", "doctor"]) == 0
    out = capsys.readouterr().out
    assert "All checks passed." in out and SECRET not in out
    assert len(good_env["sent"]) == 1
    (args, kwargs), = good_env["proxy"]
    assert args[:2] == ("github", "GET") and kwargs["purpose"] == "doctor"


def test_no_send_sends_nothing(good_env):
    assert doctor_cli.main(["watcher", "doctor", "--no-send"]) == 0
    assert good_env["sent"] == []


def test_missing_values_are_named_and_nothing_is_sent(good_env, monkeypatch, capsys):
    monkeypatch.delenv("TELEGRAM_CHAT_ID")
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET")
    assert doctor_cli.main(["watcher", "doctor"]) == 1
    out = capsys.readouterr().out
    assert "TELEGRAM_CHAT_ID" in out and "GITHUB_WEBHOOK_SECRET" in out
    assert good_env["sent"] == []


def test_group_chat_id_fails_clearly(good_env, monkeypatch, capsys):
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100123456789")
    assert doctor_cli.main(["watcher", "doctor", "--no-send"]) == 1
    out = capsys.readouterr().out
    assert "TELEGRAM_CHAT_ID must be a positive private-chat user ID" in out


def test_a_ci_token_in_this_process_fails(good_env, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", SECRET)
    assert doctor_cli.main(["watcher", "doctor"]) == 1
    out = capsys.readouterr().out
    assert "GITHUB_TOKEN visible here" in out and SECRET not in out


def test_proxy_error_gets_a_plain_hint(good_env, monkeypatch, capsys):
    def refuse(*a, **k):
        raise urllib.error.HTTPError("http://proxy", 401, "Unauthorized", {}, None)
    monkeypatch.setattr(proxy_client, "request", refuse)
    assert doctor_cli.main(["watcher", "doctor"]) == 1
    assert "token in .env.ci is wrong or expired" in capsys.readouterr().out


def test_bad_watcher_yaml_fails(good_env, tmp_path, monkeypatch, capsys):
    (tmp_path / "bad.yaml").write_text("repo: a/b\n")
    monkeypatch.setenv("WATCHER_CONFIG", str(tmp_path / "bad.yaml"))
    assert doctor_cli.main(["watcher", "doctor"]) == 1
    assert "unknown setting" in capsys.readouterr().out


def test_python_outside_a_virtual_environment_fails(good_env, monkeypatch, capsys):
    monkeypatch.delenv("WATCHER_ALLOW_SYSTEM_PYTHON")
    monkeypatch.setattr(doctor_cli.sys, "prefix", doctor_cli.sys.base_prefix)
    assert doctor_cli.main(["watcher", "doctor"]) == 1
    assert "conda deactivate" in capsys.readouterr().out


def test_a_repo_missing_from_the_proxys_list_says_how_to_fix_it(good_env, monkeypatch, capsys):
    def refused(*a, **k):
        raise urllib.error.HTTPError("http://proxy", 403, "Forbidden", {},
                                     io.BytesIO(b"repo 'acme/shop-ci' is not on the allowlist"))
    monkeypatch.setattr(proxy_client, "request", refused)
    assert doctor_cli.main(["watcher", "doctor", "--no-send"]) == 1
    assert "watcher.yaml" in capsys.readouterr().out
