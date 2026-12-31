"""GitHub Actions adapter: webhook parsing and the API calls the agent needs (Stage 1).

Stage 1b adds ci/gitlab.py with the same three functions, so the rest of the code
does not care which CI system a failure came from.
"""

import hashlib
import hmac
import json
import os
import urllib.error
import urllib.parse
import urllib.request

from ci import proxy_client

API = ""  # Stage 5b: paths only; ci/proxy_client.py sends them through the CI proxy, which adds the token
MAX_LOG_LINES = 300


def allowed_repos() -> set[str]:
    """Repos the agent may read. Anything else is refused, even if a webhook names it."""
    return {r.strip().lower() for r in os.getenv("ALLOWED_REPOS", "").split(",") if r.strip()}


# ---------- 1. Is this webhook really from GitHub? ----------

def verify_signature(body: bytes, signature_header: str | None, secret: str) -> bool:
    """GitHub signs each delivery with HMAC-SHA256 of the raw body using your webhook secret."""
    if not secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)  # constant-time compare


# ---------- 2. Turn a webhook into an inbox event (or ignore it) ----------

def parse_webhook(event_type: str, payload: dict) -> dict | None:
    """Return a small, trimmed event for failed workflow runs; None for everything else."""
    if event_type != "workflow_run" or payload.get("action") != "completed":
        return None
    run = payload.get("workflow_run", {})
    if run.get("conclusion") not in {"failure", "timed_out"}:
        return None
    repo = payload.get("repository", {}).get("full_name", "")
    if repo.lower() not in allowed_repos():
        return None
    return {
        "provider": "github",
        "repo": repo,
        "run_id": run.get("id"),
        "workflow": run.get("name"),
        "branch": run.get("head_branch"),
        "commit": (run.get("head_sha") or "")[:7],
        "title": run.get("display_title"),  # the commit message: written by people, so untrusted
        "conclusion": run.get("conclusion"),
        "trigger": run.get("event"),  # push, pull_request, schedule, workflow_dispatch
        "workflow_id": run.get("workflow_id"),
        "run_attempt": run.get("run_attempt", 1),
        "url": run.get("html_url"),
    }


# ---------- 3. API calls, used as agent tools ----------

def _get(path: str) -> bytes:
    """GET an API path through the CI proxy (Stage 5b). This process holds no GitHub token."""
    return proxy_client.request("github", "GET", path)


def _check_repo(repo: str) -> str | None:
    if repo.lower() not in allowed_repos():
        return f"ERROR: repo '{repo}' is not in ALLOWED_REPOS."
    return None


def failed_jobs(repo: str, run_id: int) -> list[dict]:
    """Structured list of failed jobs, used by both the agent tool and deterministic detection."""
    if err := _check_repo(repo):
        raise PermissionError(err)
    data = json.loads(_get(f"{API}/repos/{repo}/actions/runs/{int(run_id)}/jobs?filter=latest"))
    jobs = []
    for job in data.get("jobs", []):
        if job.get("conclusion") in {"success", "skipped", None}:
            continue
        failed_steps = [s["name"] for s in job.get("steps", []) if s.get("conclusion") == "failure"]
        jobs.append({
            "id": job["id"],
            "name": job["name"],
            "conclusion": job.get("conclusion"),
            "failed_steps": failed_steps,
            "failure_reason": None,  # GitHub has no per-job failure reason
        })
    return jobs


def job_log_text(repo: str, job_id: int) -> str:
    """The full raw log of one job. Never logged as-is: only short, redacted excerpts are kept."""
    if err := _check_repo(repo):
        raise PermissionError(err)
    return _get(f"{API}/repos/{repo}/actions/jobs/{int(job_id)}/logs").decode(errors="replace")


def list_failed_jobs(repo: str, run_id: int) -> str:
    if err := _check_repo(repo):
        return err
    lines = [
        f"job_id={j['id']} name='{j['name']}' conclusion={j['conclusion']} failed_steps={j['failed_steps']}"
        for j in failed_jobs(repo, run_id)
    ]
    return "\n".join(lines) or "No failed jobs found for this run."


def get_job_log(repo: str, job_id: int) -> str:
    if err := _check_repo(repo):
        return err
    lines = job_log_text(repo, job_id).splitlines()
    start = max(0, len(lines) - MAX_LOG_LINES)
    header = f"[job {job_id}: {len(lines)} lines total, showing the last {len(lines) - start}]"
    return header + "\n" + "\n".join(lines[start:])


# ---------- 4. Outcome checks (Stage 2): what happened after the failure? ----------

def _run_summary(run: dict) -> dict:
    return {
        "run_id": run["id"],
        "attempt": run.get("run_attempt", 1),
        "status": run.get("status"),              # queued | in_progress | completed
        "conclusion": run.get("conclusion"),      # success | failure | cancelled | timed_out | ...
        "completed_at": run.get("updated_at"),
    }


def get_run(repo: str, run_id: int) -> dict:
    if err := _check_repo(repo):
        raise PermissionError(err)
    return _run_summary(json.loads(_get(f"{API}/repos/{repo}/actions/runs/{int(run_id)}")))


def later_runs(repo: str, branch: str, after_run_id: int, workflow_id: int | None = None) -> list[dict]:
    """Completed runs on the same branch (and workflow) that started after the failed one, newest first."""
    if err := _check_repo(repo):
        raise PermissionError(err)
    query = urllib.parse.urlencode({"branch": branch, "status": "completed", "per_page": 20})
    base = f"{API}/repos/{repo}/actions/workflows/{int(workflow_id)}/runs" if workflow_id else f"{API}/repos/{repo}/actions/runs"
    runs = json.loads(_get(f"{base}?{query}")).get("workflow_runs", [])
    return [_run_summary(r) for r in runs if r["id"] > int(after_run_id)]


# ---------- 5. Acting on an approval (Stage 5b) ----------

def rerun(repo: str, run_id: int) -> int:
    """Re-run only the failed jobs of a run. GitHub keeps the run ID and adds an attempt.

    Called by the watcher after the maintainer approves a retry, never by the agent.
    Returns the run ID to watch for the outcome.
    """
    if err := _check_repo(repo):
        raise PermissionError(err)
    proxy_client.request("github", "POST", f"/repos/{repo}/actions/runs/{int(run_id)}/rerun-failed-jobs", purpose="rerun")
    return int(run_id)
