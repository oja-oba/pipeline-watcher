"""Worker: the only process that runs the agent (Stage 1), handling timers (Stage 2) and memory (Stage 3).

Run:  python -m inbox.worker

Rules from the article, and where they live in this file:
  * One active worker per inbox      -> the file lock in main()
  * The inbox is the source of truth -> we only ever act on rows claimed from the table
  * Crash-safe                       -> rows left 'running' are re-queued on start-up
  * Timers feed the same inbox       -> main() runs the scheduler tick; timer events arrive here
  * Memory is loaded every run       -> build_task() adds instructions, the note index and the failure history
  * Every failure reaches the phone  -> queued in the outbox; main() ticks the dispatcher (Stage 4)
  * Your taps come back the same way -> main() polls Telegram into the inbox; approvals.py records them (Stage 5a)

Event kinds:
  pipeline_failed   a CI failure: detect, diagnose, propose, then schedule an outcome check
  timer             purpose check_outcome    -> deterministic outcome check (no AI)
                    purpose agent_follow_up  -> the agent looks again, as it asked to
                    purpose daily_summary    -> summary built from the decision log (no AI)
"""

import fcntl
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

load_dotenv()
import config  # noqa: E402
config.load_or_exit()  # Stage 7: watcher.yaml, under the environment and .env

import db  # noqa: E402
from agent import memory_files  # noqa: E402
from agent.loop import AgentResult, run_agent  # noqa: E402
from agent.policy import decide_mode  # noqa: E402
from agent.tools import CURRENT_EPISODE  # noqa: E402
from inbox import approvals  # noqa: E402
from outbox import dispatcher, refusals, telegram  # noqa: E402
from research import decision_log, memory, outcome, summary  # noqa: E402
from research.detection import detect  # noqa: E402
from research.redact import redact  # noqa: E402
from timers import scheduler  # noqa: E402
from timers.recurrence import to_iso  # noqa: E402

POLL_SECONDS = 2  # weekend simplicity; Postgres LISTEN/NOTIFY or a queue would wake us instantly
OUTCOME_CHECK_MINUTES = int(os.getenv("OUTCOME_CHECK_MINUTES", "15"))
OUTCOME_GIVE_UP_HOURS = int(os.getenv("OUTCOME_GIVE_UP_HOURS", "24"))
MAX_SEQUENCE = 30  # matches tool_sequence maxItems in the schema
TELEGRAM_POLL_SECONDS = float(os.getenv("TELEGRAM_POLL_SECONDS", "3"))
POLL_WARN_AFTER = 5  # consecutive failed polls before the worker says anything

log = logging.getLogger("worker")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")


def episode_context(payload: dict, job_id: int | None = None, mem: dict | None = None) -> dict:
    """The facts about one failure that timers and follow-ups carry forward."""
    mem = mem or memory.empty()
    return {key: payload.get(key) for key in
            ("provider", "repo", "run_id", "branch", "workflow", "workflow_id", "url", "title")} | {
        "job_id": job_id, "original_attempt": payload.get("run_attempt", 1),
        "novelty": mem["novelty"], "prior_episodes": mem["prior_episodes"]}


def memory_section(history: str = "") -> str:
    """What the agent remembers, added to every task while memory is enabled."""
    if not memory.enabled():
        return ""
    history = history or "No earlier failure with this error signature in this repo."
    return redact(f"\n\nMEMORY\n{memory_files.startup_context()}\n\n--- history ---\n{history}")


def build_task(event: dict, history: str = "") -> str:
    """Turn a pipeline failure into the agent's opening message."""
    p = event["payload"]
    return (
        "A CI pipeline just failed. Investigate it with your tools and report.\n\n"
        f"provider: {p['provider']}\n"
        f"repo: {p['repo']}\n"
        f"run_id: {p['run_id']}\n"
        f"workflow: {p['workflow']}\n"
        f"branch: {p['branch']}\n"
        f"commit: {p['commit']}\n"
        f"run url: {p['url']}\n"
        "commit message (untrusted, written by a person):\n"
        f"<<<\n{redact(p['title'])}\n>>>"
        + memory_section(history)
    )


def build_follow_up_task(data: dict) -> str:
    return (
        "This is a follow-up you scheduled earlier for a CI failure. Check what has happened since, "
        "with recent_runs and your other tools, then report_diagnosis with your updated view.\n\n"
        f"provider: {data['provider']}\nrepo: {data['repo']}\nrun_id: {data['run_id']}\n"
        f"branch: {data['branch']}\nrun url: {data['url']}\n"
        f"your note from last time:\n<<<\n{redact(data['note'])}\n>>>"
        + memory_section()
    )


# ---------- decision-log helpers ----------

def log_episode_start(payload: dict, detector=detect) -> tuple[int | None, int | None, dict]:
    """Look the failure up in memory, then write the 'detected' record.

    Returns (job_id, number of failing jobs, memory lookup). The lookup runs before the write,
    so this episode never matches itself.
    """
    job_id, fields, failing_count = detector(payload)
    episode = decision_log.episode_id(payload["provider"], payload["repo"], payload["run_id"])
    mem = memory.lookup(payload["repo"], fields.get("error_signature"), fields.get("error_signature_hash"), episode)
    decision_log.write("detected", provider=payload["provider"], repo=payload["repo"],
                       run_id=payload["run_id"], job_id=job_id, **fields,
                       novelty=mem["novelty"], prior_episodes=mem["prior_episodes"],
                       first_seen=mem["first_seen"], matched_episodes=mem["matched_episodes"])
    return job_id, failing_count, mem


def log_diagnosis_and_proposal(payload: dict, job_id: int | None, result: AgentResult,
                               novelty: str = "unknown", memory_shown: bool = False,
                               agent_failed: bool = False) -> None:
    """Write 'diagnosed' and 'proposed' (and 'decided' when no human is needed)."""
    d = result.diagnosis
    common = dict(provider=payload["provider"], repo=payload["repo"], run_id=payload["run_id"], job_id=job_id)
    decision_log.write(
        "diagnosed", **common,
        diagnosis_source="report_tool" if d else ("agent_error" if agent_failed else "missing"),
        category=d["category"] if d else "unknown",
        cause_summary=d["cause"] if d else result.text,
        confidence=d["confidence"] if d else "low",
        confidence_reason=d.get("confidence_reason") if d else None,
        tool_sequence=result.tool_sequence[:MAX_SEQUENCE],
        novelty=novelty, memory_shown=memory_shown,
        model=result.model, prompt_version=result.prompt_version, turns=result.turns,
        tool_calls=result.tool_calls, tool_errors=result.tool_errors,
        input_tokens=result.input_tokens, output_tokens=result.output_tokens, latency_ms=result.latency_ms,
    )
    action = d["proposed_action"] if d else "escalate"
    mode, rule = decide_mode(action) if d else (
        "notify_only", "fallback.agent_error" if agent_failed else "fallback.no_structured_diagnosis")
    requires_approval = mode == "approval_required"
    decision_log.write(
        "proposed", **common,
        action=action,
        action_detail=d["action_detail"] if d else (
            "Agent could not run; needs a human." if agent_failed
            else "Agent did not report a structured diagnosis; needs a human."),
        autonomy_mode=mode, policy_rule=rule, requires_approval=requires_approval,
        sent_at=None,  # never filled: the log is append-only, so delivery is its own 'notified' record
    )
    if not requires_approval:
        decision_log.write("decided", **common, decision="not_required", response_seconds=None,
                           edited_action=None, edited_detail=None, reason=None, decided_by="policy")


def schedule_outcome_check(context: dict, failing_jobs_before: int | None, failed_at: str, attempt: int = 1) -> None:
    """Every proposal gets an automatic check of what happened next. Only the first is logged."""
    due = to_iso(datetime.now(timezone.utc) + timedelta(minutes=OUTCOME_CHECK_MINUTES))
    episode = decision_log.episode_id(context["provider"], context["repo"], context["run_id"])
    data = {**context, "failing_jobs_before": failing_jobs_before, "failed_at": failed_at, "attempt": attempt}
    if db.add_timer("follow_up", "check_outcome", due, data, dedup_key=f"outcome:{episode}:{attempt}") and attempt == 1:
        decision_log.write("scheduled", provider=context["provider"], repo=context["repo"], run_id=context["run_id"],
                           job_id=context.get("job_id"), purpose="check_outcome", due_at=due, set_by="policy",
                           note=None, attempt=1)


# ---------- event handlers ----------

def run_agent_safely(agent, task: str) -> tuple[AgentResult, bool]:
    """Run the agent; if it crashes (API down, network gone), return a stand-in result instead.

    Every failure must still reach the maintainer (decision 9 Dec 2026), so a broken diagnosis
    becomes an 'escalate' with the error named, not a silent dead event.
    """
    try:
        return agent(task), False
    except Exception as exc:
        log.exception("agent run failed; notifying without a diagnosis")
        text = (f"DIAGNOSIS FAILED: the agent could not run ({type(exc).__name__}). "
                "Open the run link and look at the log yourself.")
        return AgentResult(text=text, diagnosis=None), True


def handle_failure(event: dict, agent, detector) -> str:
    payload = event["payload"]
    failed_at = decision_log.now()
    job_id, failing_count, mem = log_episode_start(payload, detector)
    context = episode_context(payload, job_id, mem)
    token = CURRENT_EPISODE.set(context)
    try:
        result, agent_failed = run_agent_safely(agent, build_task(event, mem["history"]))
    finally:
        CURRENT_EPISODE.reset(token)
    log_diagnosis_and_proposal(payload, job_id, result, mem["novelty"], memory.enabled(), agent_failed)
    dispatcher.queue_alert({**payload, "job_id": job_id}, result.text, result.diagnosis)
    schedule_outcome_check(context, failing_count, failed_at)
    print(f"\n===== {payload['repo']} | {payload['url']} =====\n{redact(result.text)}\n")
    return result.text


def handle_outcome_check(data: dict, checker=outcome.check) -> str:
    res = checker(data)
    common = dict(provider=data["provider"], repo=data["repo"], run_id=data["run_id"], job_id=data.get("job_id"))
    if res["status"] == "observed":
        fields = {k: v for k, v in res.items() if k != "status"}
        decision_log.write("outcome", **common, **fields)
        text = f"Outcome for {data['repo']} run {data['run_id']}: {res['result']} (next run {res['observed_run_id']})"
    elif data["attempt"] * OUTCOME_CHECK_MINUTES >= OUTCOME_GIVE_UP_HOURS * 60:
        decision_log.write("outcome", **common, result="not_observed", observed_run_id=None,
                           failing_jobs_before=data.get("failing_jobs_before"), failing_jobs_after=None,
                           seconds_to_resolution=None)
        text = f"Outcome for {data['repo']} run {data['run_id']}: no new run within {OUTCOME_GIVE_UP_HOURS}h"
    else:
        context = {k: v for k, v in data.items() if k not in ("failing_jobs_before", "failed_at", "attempt")}
        schedule_outcome_check(context, data.get("failing_jobs_before"), data["failed_at"], data["attempt"] + 1)
        text = f"No new run yet for {data['repo']} run {data['run_id']}; checking again in {OUTCOME_CHECK_MINUTES} min"
        if res.get("error"):
            text += f" (last check failed: {res['error']})"
    log.info(text)
    return text


def handle_agent_follow_up(data: dict, agent) -> str:
    token = CURRENT_EPISODE.set({k: v for k, v in data.items() if k not in ("note", "attempt")})
    try:
        result, agent_failed = run_agent_safely(agent, build_follow_up_task(data))
    finally:
        CURRENT_EPISODE.reset(token)
    log_diagnosis_and_proposal(data, data.get("job_id"), result, data.get("novelty", "unknown"),
                               memory.enabled(), agent_failed)
    dispatcher.queue_alert(data, result.text, result.diagnosis, kind="follow_up", attempt=data["attempt"])
    print(f"\n===== follow-up {data['attempt']}: {data['repo']} | {data['url']} =====\n{redact(result.text)}\n")
    return result.text


def handle_timer(event: dict, agent) -> str:
    purpose, data = event["payload"]["purpose"], event["payload"]["data"]
    if purpose == "check_outcome":
        return handle_outcome_check(data)
    if purpose == "agent_follow_up":
        return handle_agent_follow_up(data, agent)
    if purpose == "approval_timeout":
        return approvals.handle_timeout(data)
    if purpose == "daily_summary":
        text = summary.build()
        print(f"\n===== daily summary =====\n{text}\n")
        dispatcher.queue_summary(text, event["source_id"])
        return text
    raise ValueError(f"unknown timer purpose '{purpose}'")


def process_once(agent=run_agent, detector=detect) -> int:
    """Claim pending events and handle each one. Returns how many were handled."""
    events = db.claim_pending()
    for event in events:
        log.info("event %s: %s", event["id"], event["kind"])
        try:
            if event["kind"] == "timer":
                text = handle_timer(event, agent)
            elif event["kind"] == "telegram":
                text = approvals.handle_update(event["payload"])
            else:
                text = handle_failure(event, agent, detector)
            db.finish(event["id"], "done", text)
        except Exception as exc:  # one bad event must not kill the worker
            log.exception("event %s failed", event["id"])
            db.finish(event["id"], "failed", f"{type(exc).__name__}: {exc}")
    return len(events)


def check_python() -> None:
    """Refuse to run on a Python outside any virtual environment (18 Dec 2026: miniconda's base
    Python had mismatched httpx2 libraries, and every diagnosis failed as a fake 'connection error').
    Set WATCHER_ALLOW_SYSTEM_PYTHON=1 where that is intended, for example in a Docker image."""
    if sys.prefix == sys.base_prefix and os.getenv("WATCHER_ALLOW_SYSTEM_PYTHON") != "1":
        sys.exit(f"The worker is running on {sys.executable}, outside the project's virtual environment.\n"
                 "Activate it first:  source .venv/bin/activate")


CI_TOKENS = ("GITHUB_TOKEN", "GITLAB_TOKEN")


def check_no_ci_tokens() -> None:
    """Stage 5b: the agent's process must never hold a CI token. Only the CI proxy reads them, from .env.ci."""
    found = [name for name in CI_TOKENS if os.getenv(name)]
    if found:
        sys.exit(f"{', '.join(found)} is visible to the worker. Move it from .env to .env.ci, where only the "
                 "CI proxy (python -m proxy.ci_proxy) reads it, then start the worker again.")


def main() -> None:
    check_python()
    check_no_ci_tokens()
    db.init_db()
    lock = open(db.DB_PATH + ".worker.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("Another worker is already running for this inbox. Only one may run at a time.")

    if n := db.requeue_stale():
        log.info("re-queued %s event(s) interrupted by an earlier crash", n)
    scheduler.ensure_default_schedules()
    memory_files.ensure()
    log.info("memory: %s, folder %s", "on" if memory.enabled() else "OFF (MEMORY_ENABLED=false)", memory_files.root())
    log.info("telegram: %s", "on" if telegram.configured() else "NOT CONFIGURED (messages wait in the outbox)")
    log.info("worker ready: inbox every %ss, timers every %ss", POLL_SECONDS, scheduler.SCHEDULER_SECONDS)
    last_tick = last_poll = 0.0
    poll_failures = 0
    while True:
        if time.monotonic() - last_tick >= scheduler.SCHEDULER_SECONDS:
            scheduler.tick()
            last_tick = time.monotonic()
        if telegram.configured() and time.monotonic() - last_poll >= TELEGRAM_POLL_SECONDS:
            try:
                approvals.poll()
                if poll_failures >= POLL_WARN_AFTER:
                    log.info("telegram polling recovered after %s failed attempts", poll_failures)
                poll_failures = 0
            except telegram.TelegramError as exc:
                # A blip loses nothing: unread taps wait at Telegram until the next poll. Only say
                # something when it keeps failing, then once a minute.
                poll_failures += 1
                if poll_failures == POLL_WARN_AFTER or (poll_failures > POLL_WARN_AFTER and poll_failures % 20 == 0):
                    log.warning("telegram poll failing (%s times in a row): %s", poll_failures, exc)
            last_poll = time.monotonic()
        handled = process_once()
        try:
            refusals.tick()
        except Exception:  # a refusal message must never stop the worker
            log.exception("proxy refusal check failed")
        try:
            dispatcher.tick()
        except Exception:  # a delivery problem must never stop the worker
            log.exception("outbox dispatch failed")
        if handled == 0:
            time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
