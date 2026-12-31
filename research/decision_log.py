"""The decision log: append-only JSONL research records, one line per step of an episode.

Usage:
    from research import decision_log
    decision_log.write("detected", provider="github", repo="acme/shop-ci",
                       run_id=123, job_id=456, ci_conclusion="failure", ...)

Guarantees:
  * Every string is redacted and length-limited before it is written.
  * Every record is validated against research/decision_record.schema.json. A record that
    fails validation is NOT written (unknown fields included), and a warning is logged.
  * Writing never raises: a broken log must never stop the watcher from working.
  * Appends happen under an exclusive file lock, one line per write, flushed to disk.
"""

import fcntl
import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

from research.redact import clip, redact
from version import __version__

SCHEMA_VERSION = "1.4.0"
SCHEMA_PATH = Path(__file__).with_name("decision_record.schema.json")
PLATFORMS = {"github": "github_actions", "gitlab": "gitlab_ci"}

# A proposal with no Telegram answer after this long is recorded as decision="no_response" (Stage 5).
NO_RESPONSE_AFTER = timedelta(hours=int(os.getenv("DECISION_NO_RESPONSE_HOURS", "24")))

# (max characters, max lines) for free-text fields. Anything not listed gets 200 characters, 1 line.
TEXT_LIMITS = {
    "log_excerpt": (2000, 20),
    "error_signature": (300, 1),
    "cause_summary": (500, None),
    "confidence_reason": (300, None),
    "note": (500, None),
    "action_detail": (500, None),
    "edited_detail": (500, None),
    "reason": (500, None),
    "error": (500, None),
    "detection_error": (500, None),
}
# Structural fields: never rewritten by redaction (they are IDs, enums or timestamps we produced).
STRUCTURAL = {"schema_version", "record_id", "episode_id", "record_type", "ts", "platform", "repo",
              "watcher_version", "sent_at", "due_at", "error_signature_hash", "commit_sha", "model", "prompt_version",
              "first_seen", "note_path", "novelty", "channel", "message_kind"}

log = logging.getLogger("decision_log")
_validator = Draft202012Validator(json.loads(SCHEMA_PATH.read_text()), format_checker=FormatChecker())


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def episode_id(provider: str, repo: str, run_id: int) -> str:
    return f"{PLATFORMS.get(provider, provider)}:{repo}:{run_id}"


def log_dir() -> Path:
    return Path(os.getenv("DECISION_LOG_DIR", "data"))


def _clean(fields: dict) -> dict:
    out = {}
    for key, value in fields.items():
        if isinstance(value, str) and key not in STRUCTURAL:
            max_chars, max_lines = TEXT_LIMITS.get(key, (200, 1))
            value = clip(redact(value), max_chars, max_lines)
        out[key] = value
    return out


def build(record_type: str, *, provider: str, repo: str, run_id: int, job_id: int | None = None,
          ts: str | None = None, **fields) -> dict:
    record = {
        "schema_version": SCHEMA_VERSION,
        "record_id": str(uuid.uuid4()),
        "episode_id": episode_id(provider, repo, run_id),
        "record_type": record_type,
        "ts": ts or now(),
        "platform": PLATFORMS.get(provider, provider),
        "repo": repo,
        "run_id": int(run_id),
        "job_id": int(job_id) if job_id is not None else None,
        "watcher_version": __version__,
    }
    record.update(_clean(fields))
    return record


def validation_errors(record: dict) -> list[str]:
    return [f"{'/'.join(map(str, e.path)) or '(record)'}: {e.message}" for e in _validator.iter_errors(record)]


def write(record_type: str, **kwargs) -> dict | None:
    """Build, check and append one record. Returns the record, or None if it was not written."""
    try:
        record = build(record_type, **kwargs)
        if errors := validation_errors(record):
            log.warning("decision record NOT written (%s): %s", record_type, "; ".join(errors[:5]))
            return None
        directory = log_dir()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"decisions-{record['ts'][:7]}.jsonl"
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        with open(path, "a", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                f.write(line)
                f.flush()
                os.fsync(f.fileno())
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
        return record
    except Exception:  # the log must never break the watcher
        log.exception("decision record NOT written (%s): unexpected error", record_type)
        return None
