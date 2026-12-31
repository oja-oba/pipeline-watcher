"""Deterministic failure detection: what the CI system says failed, before any model is involved.

This is the "failure as detected" half of each research episode. It uses the same CI
adapters as the agent's tools, but no AI: the same failure always produces the same record,
whichever model or prompt is in use.
"""

import hashlib
import re

from ci import github, gitlab

PROVIDERS = {"github": github, "gitlab": gitlab}

# GitHub prefixes every log line with a timestamp; GitLab adds section markers and ANSI colours.
TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s?")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\x1b\][^\x07]*\x07")
GITLAB_SECTION = re.compile(r"section_(?:start|end):\d+:[\w.\-]+\r?")
ERROR_LINE = re.compile(
    r"(##\[error\]|\bERROR\b|\bError\b|\berror:|Exception\b|Traceback|\bFAILED\b|^E\s{2,}|\bfatal\b|exit code [1-9])")
EXCERPT_LINES = 20


def clean_lines(log_text: str) -> list[str]:
    lines = []
    for raw in log_text.splitlines():
        line = GITLAB_SECTION.sub("", ANSI.sub("", TIMESTAMP.sub("", raw))).rstrip()
        if line.strip():
            lines.append(line)
    return lines


def excerpt(lines: list[str]) -> str:
    """The error lines if there are any (up to 20), otherwise the last 20 lines."""
    errors = [line for line in lines if ERROR_LINE.search(line)]
    chosen = errors[:EXCERPT_LINES] if errors else lines[-EXCERPT_LINES:]
    return "\n".join(chosen)


def signature(lines: list[str]) -> tuple[str | None, str | None]:
    """A normalised first error line, so the same failure groups together across runs."""
    first = next((line for line in lines if ERROR_LINE.search(line) and "exit code" not in line), None)
    first = first or next((line for line in lines if ERROR_LINE.search(line)), None)
    if first is None:
        return None, None
    sig = first.strip()
    sig = re.sub(r"\b[0-9a-f]{7,40}\b", "<hex>", sig)
    sig = re.sub(r"\d+(?:\.\d+)?", "<num>", sig)
    sig = re.sub(r"\s+", " ", sig)[:300]
    return sig, hashlib.sha256(sig.encode()).hexdigest()[:16]


def detect(event: dict) -> tuple[int | None, dict, int | None]:
    """Return (job_id, fields for a 'detected' record, number of failing jobs).

    Never raises: errors are recorded in the detection_error field instead.
    """
    conclusion = "timed_out" if event.get("conclusion") == "timed_out" else "failure"
    fields = {
        "ci_conclusion": conclusion,
        "ci_failure_reason": None,
        "failing_job": None,
        "failing_step": None,
        "error_signature": None,
        "error_signature_hash": None,
        "log_excerpt": None,
        "branch": event.get("branch"),
        "commit_sha": event.get("commit"),
        "trigger": event.get("trigger"),
        "detection_error": None,
    }
    job_id = failing_count = None
    try:
        ci = PROVIDERS[event["provider"]]
        jobs = ci.failed_jobs(event["repo"], event["run_id"])
        failing_count = len(jobs)
        if not jobs:
            fields["detection_error"] = "no failed jobs returned by the CI API"
            return None, fields, failing_count
        job = jobs[0]
        job_id = job["id"]
        fields["failing_job"] = job["name"]
        fields["failing_step"] = job["failed_steps"][0] if job["failed_steps"] else None
        fields["ci_failure_reason"] = job.get("failure_reason")
        lines = clean_lines(ci.job_log_text(event["repo"], job_id))
        fields["log_excerpt"] = excerpt(lines) or None
        fields["error_signature"], fields["error_signature_hash"] = signature(lines)
    except Exception as exc:  # e.g. HTTP 404 from a token without access
        fields["detection_error"] = f"{type(exc).__name__}: {exc}"
    return job_id, fields, failing_count
