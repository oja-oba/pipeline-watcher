"""GitLab CI adapter: the same three jobs as ci/github.py (Stage 1b).

Differences from GitHub worth knowing:
  * GitLab does not sign the body. It sends your secret back in the X-Gitlab-Token header,
    so verification is a constant-time string compare, not an HMAC.
  * A "run" is a pipeline; a project is addressed by its URL-encoded path, e.g. acme-group%2Fshop-ci.
  * Logs are called "traces".
"""

import hmac
import json
import os
import urllib.parse
import urllib.request

from ci import proxy_client

MAX_LOG_LINES = 300


def api_base() -> str:
    return os.getenv("GITLAB_URL", "https://gitlab.com").rstrip("/") + "/api/v4"


def allowed_projects() -> set[str]:
    return {p.strip().lower() for p in os.getenv("ALLOWED_GITLAB_PROJECTS", "").split(",") if p.strip()}


# ---------- 1. Is this webhook really from GitLab? ----------

def verify_token(token_header: str | None, secret: str) -> bool:
    if not secret or not token_header:
        return False
    return hmac.compare_digest(token_header, secret)


# ---------- 2. Turn a webhook into an inbox event (or ignore it) ----------

def parse_webhook(event_header: str, payload: dict) -> tuple[str, dict] | None:
    """Return (dedup_key, event) for failed pipelines; None for everything else.

    GitLab sends a Pipeline Hook on every status change, so the dedup key is project + pipeline
    + status + finish time: the same failure is stored once, however often it is sent, but a
    retried pipeline that fails again (same ID, new finish time) is a new event. GitLab does
    not number attempts, so inbox/handler.py counts them and sets run_attempt.
    """
    if event_header != "Pipeline Hook" or payload.get("object_kind") != "pipeline":
        return None
    attrs = payload.get("object_attributes", {})
    if attrs.get("status") != "failed":
        return None
    project = payload.get("project", {})
    path = project.get("path_with_namespace", "")
    if path.lower() not in allowed_projects():
        return None
    commit = payload.get("commit") or {}
    pipeline_id = attrs.get("id")
    event = {
        "provider": "gitlab",
        "repo": path,
        "run_id": pipeline_id,
        "workflow": attrs.get("name") or "pipeline",
        "branch": attrs.get("ref"),
        "commit": (attrs.get("sha") or "")[:7],
        "title": commit.get("title") or (commit.get("message") or "").split("\n")[0],  # untrusted
        "conclusion": attrs.get("status"),
        "trigger": attrs.get("source"),  # push, merge_request_event, schedule, web
        "url": attrs.get("url") or f"{project.get('web_url', '')}/-/pipelines/{pipeline_id}",
    }
    return f"{project.get('id')}:{pipeline_id}:failed:{attrs.get('finished_at') or ''}", event


# ---------- 3. API calls, used as agent tools ----------

def _get(path: str) -> bytes:
    """GET an API path through the CI proxy (Stage 5b). This process holds no GitLab token."""
    return proxy_client.request("gitlab", "GET", path)


def _project(repo: str) -> str | None:
    if repo.lower() not in allowed_projects():
        return None
    return urllib.parse.quote(repo, safe="")


def _require_project(repo: str) -> str:
    pid = _project(repo)
    if pid is None:
        raise PermissionError(f"ERROR: project '{repo}' is not in ALLOWED_GITLAB_PROJECTS.")
    return pid


def failed_jobs(repo: str, run_id: int) -> list[dict]:
    """Structured list of failed jobs, used by both the agent tool and deterministic detection."""
    pid = _require_project(repo)
    jobs = json.loads(_get(f"/projects/{pid}/pipelines/{int(run_id)}/jobs?scope[]=failed"))
    return [{
        "id": j["id"],
        "name": j["name"],
        "stage": j.get("stage"),
        "conclusion": j.get("status"),
        "failed_steps": [],  # GitLab jobs have no separate steps
        "failure_reason": j.get("failure_reason"),
    } for j in jobs]


def job_log_text(repo: str, job_id: int) -> str:
    """The full raw trace of one job. Never logged as-is: only short, redacted excerpts are kept."""
    pid = _require_project(repo)
    return _get(f"/projects/{pid}/jobs/{int(job_id)}/trace").decode(errors="replace")


def list_failed_jobs(repo: str, run_id: int) -> str:
    if _project(repo) is None:
        return f"ERROR: project '{repo}' is not in ALLOWED_GITLAB_PROJECTS."
    lines = [
        f"job_id={j['id']} name='{j['name']}' stage={j['stage']} "
        f"status={j['conclusion']} failure_reason={j['failure_reason']}"
        for j in failed_jobs(repo, run_id)
    ]
    return "\n".join(lines) or "No failed jobs found for this pipeline."


def get_job_log(repo: str, job_id: int) -> str:
    if _project(repo) is None:
        return f"ERROR: project '{repo}' is not in ALLOWED_GITLAB_PROJECTS."
    lines = job_log_text(repo, job_id).splitlines()
    start = max(0, len(lines) - MAX_LOG_LINES)
    header = f"[job {job_id}: {len(lines)} lines total, showing the last {len(lines) - start}]"
    return header + "\n" + "\n".join(lines[start:])


# ---------- 4. Outcome checks (Stage 2): what happened after the failure? ----------

GITLAB_CONCLUSION = {"success": "success", "failed": "failure", "canceled": "cancelled", "skipped": "skipped"}
FINISHED = set(GITLAB_CONCLUSION)


def _pipeline_summary(p: dict) -> dict:
    status = p.get("status")
    return {
        "run_id": p["id"],
        "attempt": 1,  # GitLab retries jobs inside the same pipeline instead of numbering attempts
        "status": "completed" if status in FINISHED else status,
        "conclusion": GITLAB_CONCLUSION.get(status),
        "completed_at": p.get("finished_at") or p.get("updated_at"),
    }


def get_run(repo: str, run_id: int) -> dict:
    pid = _require_project(repo)
    return _pipeline_summary(json.loads(_get(f"/projects/{pid}/pipelines/{int(run_id)}")))


def later_runs(repo: str, branch: str, after_run_id: int, workflow_id: int | None = None) -> list[dict]:
    """Finished pipelines on the same branch that started after the failed one, newest first."""
    pid = _require_project(repo)
    query = urllib.parse.urlencode({"ref": branch, "order_by": "id", "sort": "desc", "per_page": 20})
    pipelines = json.loads(_get(f"/projects/{pid}/pipelines?{query}"))
    return [_pipeline_summary(p) for p in pipelines if p["id"] > int(after_run_id) and p.get("status") in FINISHED]


# ---------- 5. Acting on an approval (Stage 5b) ----------

def rerun(repo: str, run_id: int) -> int:
    """Retry the failed jobs of a pipeline. GitLab keeps the pipeline ID.

    Called by the watcher after the maintainer approves a retry, never by the agent.
    """
    pid = _require_project(repo)
    proxy_client.request("gitlab", "POST", f"/projects/{pid}/pipelines/{int(run_id)}/retry", purpose="rerun")
    return int(run_id)
