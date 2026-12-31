"""Outcome checks: what actually happened after a failure (Stage 2).

Deterministic on purpose: the research outcome must not depend on the model's opinion.

The "next run" is, in order:
  1. a re-run of the same run (a higher attempt on GitHub, or the same GitLab pipeline turning green
     after its jobs were retried), or
  2. the first finished run on the same branch (and workflow) that started after the failed one.
Cancelled and skipped runs are not outcomes; the check keeps waiting.

Results: passed | failed_again | worse (more failing jobs than before) | not_observed (gave up).
"""

from research.detection import PROVIDERS
from timers.recurrence import parse_iso

NOT_OUTCOMES = {"cancelled", "skipped", None}


def check(data: dict) -> dict:
    """Return {"status": "pending"} or {"status": "observed", <outcome record fields>}."""
    try:
        ci = PROVIDERS[data["provider"]]
        repo, run_id = data["repo"], data["run_id"]
        observed = None

        same = ci.get_run(repo, run_id)
        retried = same["attempt"] > data.get("original_attempt", 1) or same["conclusion"] == "success"
        if same["status"] == "completed" and retried and same["conclusion"] not in NOT_OUTCOMES:
            observed = same
        else:
            later = [r for r in ci.later_runs(repo, data.get("branch"), run_id, data.get("workflow_id"))
                     if r["status"] == "completed" and r["conclusion"] not in NOT_OUTCOMES]
            if later:
                observed = min(later, key=lambda r: r["run_id"])  # the next run, not the newest
        if observed is None:
            return {"status": "pending"}

        before = data.get("failing_jobs_before")
        if observed["conclusion"] == "success":
            result, after = "passed", 0
        else:
            after = len(ci.failed_jobs(repo, observed["run_id"]))
            result = "worse" if before is not None and after > before else "failed_again"

        seconds = None
        if result == "passed" and data.get("failed_at") and observed.get("completed_at"):
            seconds = max(0.0, (parse_iso(observed["completed_at"]) - parse_iso(data["failed_at"])).total_seconds())
        return {
            "status": "observed",
            "result": result,
            "observed_run_id": observed["run_id"],
            "failing_jobs_before": before,
            "failing_jobs_after": after,
            "seconds_to_resolution": seconds,
        }
    except Exception as exc:  # an API hiccup is not an outcome: try again at the next check
        return {"status": "pending", "error": f"{type(exc).__name__}: {exc}"}
