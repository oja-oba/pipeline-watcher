import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
# A watcher.yaml in the repo root must not change what the tests see.
os.environ["WATCHER_CONFIG"] = "none"

# Fake secrets: realistic shapes, never real values. Each is built from two pieces so that
# secret scanners (GitHub push protection, the release check) never see a whole token in the source.
FAKE_GITHUB_TOKEN = "github_pat_" + "11FAKEFAKEFAKE0123456789_abcdefghijklmnopqrstuvwxyz0123456789"
FAKE_GITLAB_TOKEN = "glpat-" + "FAKEfakeFAKEfake1234"
FAKE_ANTHROPIC_KEY = "sk-ant-api03-" + "FAKEfakeFAKEfakeFAKEfakeFAKE-fake"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    import db

    monkeypatch.setenv("DECISION_LOG_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MEMORY_DIR", str(tmp_path / "memory"))
    monkeypatch.delenv("MEMORY_ENABLED", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)  # tests must never message a real phone
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", FAKE_GITHUB_TOKEN)
    monkeypatch.setenv("GITLAB_TOKEN", FAKE_GITLAB_TOKEN)
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_ANTHROPIC_KEY)
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "gh-webhook-secret-value")
    monkeypatch.setenv("GITLAB_WEBHOOK_SECRET", "gl-webhook-secret-value")
    monkeypatch.setenv("ALLOWED_REPOS", "acme/shop-ci")
    monkeypatch.setenv("ALLOWED_GITLAB_PROJECTS", "acme-group/shop-ci")
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "watcher.db"))
    db.init_db()
    return tmp_path


def read_log_lines(tmp_path):
    import json

    lines = []
    for path in sorted((tmp_path / "data").glob("decisions-*.jsonl")):
        lines += [json.loads(line) for line in path.read_text().splitlines()]
    return lines


def raw_log_text(tmp_path):
    return "".join(p.read_text() for p in (tmp_path / "data").glob("decisions-*.jsonl"))
