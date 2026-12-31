"""Tools the agent can call (Stage 0: read_log; Stage 1/1b: list_failed_jobs, get_job_log for GitHub and GitLab;
Stage 2: recent_runs, set_follow_up; Stage 3: read_note, write_note).

Each tool has two parts:
  1. A JSON schema that tells Claude what the tool does and what input it takes.
  2. A Python function that actually runs when Claude asks for it.
Claude never runs code itself. It asks, our code runs the function, and we send the result back.
"""

from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path

import db
from agent import memory_files
from ci import github, gitlab
from research import decision_log, memory
from research.redact import redact
from timers.recurrence import to_iso

# Set by the worker while it handles one failure, so tools like set_follow_up know which
# episode they belong to without the model having to (or being able to) choose it.
CURRENT_EPISODE: ContextVar[dict | None] = ContextVar("CURRENT_EPISODE", default=None)
FOLLOW_UP_MIN_MINUTES, FOLLOW_UP_MAX_MINUTES, FOLLOW_UPS_PER_EPISODE = 5, 7 * 24 * 60, 3

PROVIDERS = {"github": github, "gitlab": gitlab}

# The agent may only read files inside this folder. A model should never get an
# open-ended file reader: this is the first, smallest version of "permissions".
SAMPLES_DIR = (Path(__file__).resolve().parent.parent / "samples").resolve()

# Logs can be huge. The failure is almost always near the end, so we keep the tail.
MAX_LINES = 400

TOOL_SCHEMAS = [
    {
        "name": "read_log",
        "description": (
            "Read a CI job log file from the samples folder. Returns the last "
            f"{MAX_LINES} lines, with line numbers. Use this before diagnosing a failure."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "File name inside the samples folder, for example 'failed_test.log'.",
                }
            },
            "required": ["path"],
        },
    },
    {
        "name": "list_failed_jobs",
        "description": (
            "List the failed jobs of a CI run, with their job_id and failed step names. "
            "Call this first for a real pipeline failure, then fetch the log of the failed job."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "provider": {"type": "string", "enum": ["github", "gitlab"], "description": "The provider field from the event."},
                "repo": {"type": "string", "description": "owner/name (GitHub) or group/project (GitLab), from the event."},
                "run_id": {"type": "integer", "description": "The workflow run ID from the event."},
            },
            "required": ["provider", "repo", "run_id"],
        },
    },
    {
        "name": "get_job_log",
        "description": f"Fetch the last {github.MAX_LOG_LINES} lines of one CI job's log.",
        "input_schema": {
            "type": "object",
            "properties": {
                "provider": {"type": "string", "enum": ["github", "gitlab"], "description": "The provider field from the event."},
                "repo": {"type": "string", "description": "The repo or project path from the event."},
                "job_id": {"type": "integer", "description": "A job_id returned by list_failed_jobs."},
            },
            "required": ["provider", "repo", "job_id"],
        },
    },
]


TOOL_SCHEMAS += [
    {
        "name": "recent_runs",
        "description": ("List finished CI runs on the same branch that started after a given run, oldest first, "
                        "with their conclusion. Use it in a follow-up to see whether the pipeline recovered."),
        "input_schema": {
            "type": "object",
            "properties": {
                "provider": {"type": "string", "enum": ["github", "gitlab"]},
                "repo": {"type": "string"},
                "branch": {"type": "string"},
                "after_run_id": {"type": "integer"},
            },
            "required": ["provider", "repo", "branch", "after_run_id"],
        },
    },
    {
        "name": "set_follow_up",
        "description": ("Schedule yourself to look at this failure again later, e.g. to check whether a fix landed. "
                        f"Between {FOLLOW_UP_MIN_MINUTES} minutes and 7 days; at most {FOLLOW_UPS_PER_EPISODE} per failure. "
                        "Only when a later check would change your advice; outcomes are already checked automatically."),
        "input_schema": {
            "type": "object",
            "properties": {
                "in_minutes": {"type": "integer", "description": "How long from now."},
                "note": {"type": "string", "description": "What to check then, written for your future self."},
            },
            "required": ["in_minutes", "note"],
        },
    },
]


# Stage 3: file memory. Hidden from the agent when MEMORY_ENABLED=false (see active_tool_schemas).
MEMORY_TOOLS = {"read_note", "write_note"}
TOOL_SCHEMAS += [
    {
        "name": "read_note",
        "description": ("Read one file from your memory: a note listed in memory/index.md (notes/<name>.md or "
                        "progress/<name>.md), or instructions.md, index.md, reported.md."),
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "For example 'notes/flaky-tests.md'."}},
            "required": ["path"],
        },
    },
    {
        "name": "write_note",
        "description": ("Save something a future run would want to know and could not get from the failure history: "
                        "a pattern across failures, a repo quirk, a fix that worked. notes/ for lasting knowledge, "
                        "progress/ for a failure you are still following. Short, factual, your own words; link to runs, "
                        f"never paste logs. Update an existing note rather than adding a near-duplicate. "
                        f"At most {memory_files.WRITES_PER_EPISODE} writes per failure."),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "notes/<name>.md or progress/<name>.md, lowercase, - or _."},
                "content": {"type": "string", "description": f"The note text, at most {memory_files.MAX_WRITE_CHARS} characters."},
                "summary": {"type": "string", "description": "One line for the index, e.g. 'test_checkout is flaky on GitHub'."},
                "mode": {"type": "string", "enum": ["replace", "append"], "description": "Default replace."},
            },
            "required": ["path", "content", "summary"],
        },
    },
]

# The final tool. When Claude calls it, the loop stops and the fields become the structured
# diagnosis and proposal in the decision log. Its enums must match the decision record schema.
REPORT_TOOL = "report_diagnosis"
TOOL_SCHEMAS.append({
    "name": REPORT_TOOL,
    "description": "Report your final diagnosis and proposed action. Call this exactly once, as your last step.",
    "input_schema": {
        "type": "object",
        "properties": {
            "failed": {"type": "string", "description": "The job or step that failed, e.g. 'test / Run pytest -q'."},
            "cause": {"type": "string", "description": "Most likely root cause in one or two sentences, quoting the key log line."},
            "category": {"type": "string", "enum": ["code_bug", "test_failure", "flaky_or_timing", "infrastructure",
                                                    "dependency", "configuration", "unknown"]},
            "proposed_action": {"type": "string", "enum": ["fix", "retry", "ignore", "escalate"]},
            "action_detail": {"type": "string", "description": "One concrete next step."},
            "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
            "confidence_reason": {"type": "string", "description": "A few words on why."},
        },
        "required": ["failed", "cause", "category", "proposed_action", "action_detail",
                     "confidence", "confidence_reason"],
    },
})


def active_tool_schemas() -> list[dict]:
    """The tools offered to Claude on this run: everything, minus the note tools when memory is off."""
    if memory.enabled():
        return TOOL_SCHEMAS
    return [t for t in TOOL_SCHEMAS if t["name"] not in MEMORY_TOOLS]


def _novelty_text() -> str:
    """Novelty comes from the watcher's signature memory, not from the agent."""
    episode = CURRENT_EPISODE.get() or {}
    novelty = episode.get("novelty", "unknown")
    prior = episode.get("prior_episodes") or 0
    return f"known (seen {prior} time(s) before)" if novelty == "known" else novelty


def render_report(d: dict) -> str:
    """Turn the structured diagnosis back into the familiar phone-sized text."""
    return (
        f"FAILED: {d.get('failed', '?')}\n"
        f"CAUSE: {d.get('cause', '?')}\n"
        f"TYPE: {d.get('category', 'unknown').replace('_', ' ')}\n"
        f"NEW OR KNOWN: {_novelty_text()}\n"
        f"PROPOSED: {d.get('proposed_action', '?')}: {d.get('action_detail', '?')}\n"
        f"CONFIDENCE: {d.get('confidence', '?')}, {d.get('confidence_reason', '')}"
    )


def read_log(path: str) -> str:
    target = (SAMPLES_DIR / Path(path).name).resolve()
    if target.parent != SAMPLES_DIR:
        return "ERROR: only files inside the samples folder can be read."
    if not target.is_file():
        available = ", ".join(sorted(p.name for p in SAMPLES_DIR.glob("*.log"))) or "none"
        return f"ERROR: {target.name} not found. Available logs: {available}"

    lines = target.read_text(errors="replace").splitlines()
    start = max(0, len(lines) - MAX_LINES)
    header = f"[{target.name}: {len(lines)} lines total, showing {start + 1} to {len(lines)}]"
    body = "\n".join(f"{i + 1:>5}  {line}" for i, line in enumerate(lines[start:], start=start))
    return f"{header}\n{body}"


def recent_runs(provider: str, repo: str, branch: str, after_run_id: int) -> str:
    runs = sorted(_ci(provider).later_runs(repo, branch, after_run_id), key=lambda r: r["run_id"])
    lines = [f"run_id={r['run_id']} conclusion={r['conclusion']} completed_at={r['completed_at']}" for r in runs]
    return "\n".join(lines) or "No finished runs on this branch since then."


def set_follow_up(in_minutes: int, note: str) -> str:
    episode = CURRENT_EPISODE.get()
    if episode is None:
        return "ERROR: follow-ups can only be set while handling a pipeline failure."
    if not FOLLOW_UP_MIN_MINUTES <= int(in_minutes) <= FOLLOW_UP_MAX_MINUTES:
        return f"ERROR: in_minutes must be between {FOLLOW_UP_MIN_MINUTES} and {FOLLOW_UP_MAX_MINUTES}."
    key = f"agentfu:{decision_log.episode_id(episode['provider'], episode['repo'], episode['run_id'])}:"
    attempt = db.count_timers(key) + 1
    if attempt > FOLLOW_UPS_PER_EPISODE:
        return f"ERROR: at most {FOLLOW_UPS_PER_EPISODE} follow-ups per failure; none scheduled."
    due = to_iso(datetime.now(timezone.utc) + timedelta(minutes=int(in_minutes)))
    db.add_timer("follow_up", "agent_follow_up", due, {**episode, "note": note, "attempt": attempt},
                 dedup_key=f"{key}{attempt}")
    decision_log.write("scheduled", provider=episode["provider"], repo=episode["repo"], run_id=episode["run_id"],
                       job_id=episode.get("job_id"), purpose="agent_follow_up", due_at=due, set_by="agent",
                       note=note, attempt=attempt)
    return f"Follow-up {attempt} of {FOLLOW_UPS_PER_EPISODE} scheduled for {due} UTC."


def read_note(path: str) -> str:
    return memory_files.read_note(path)


def write_note(path: str, content: str, summary: str, mode: str = "replace") -> str:
    episode = CURRENT_EPISODE.get()
    if episode is None:
        return "ERROR: notes can only be written while handling a pipeline failure."
    episode_key = decision_log.episode_id(episode["provider"], episode["repo"], episode["run_id"])
    result = memory_files.write_note(path, content, summary, mode, episode_id=episode_key)
    if result["ok"]:
        decision_log.write("remembered", provider=episode["provider"], repo=episode["repo"], run_id=episode["run_id"],
                           job_id=episode.get("job_id"), note_path=result["note_path"],
                           write_mode=result["write_mode"], chars_written=result["chars_written"],
                           note_summary=result["note_summary"])
    return result["message"]


def _ci(provider: str):
    module = PROVIDERS.get(provider)
    if module is None:
        raise ValueError(f"unknown provider '{provider}', expected github or gitlab")
    return module


def list_failed_jobs(provider: str, repo: str, run_id: int) -> str:
    return _ci(provider).list_failed_jobs(repo, run_id)


def get_job_log(provider: str, repo: str, job_id: int) -> str:
    return _ci(provider).get_job_log(repo, job_id)


# Maps the tool name Claude uses to the Python function we run.
TOOL_FUNCTIONS = {
    "read_log": read_log,
    "list_failed_jobs": list_failed_jobs,
    "get_job_log": get_job_log,
    "recent_runs": recent_runs,
    "set_follow_up": set_follow_up,
    "read_note": read_note,
    "write_note": write_note,
}


def run_tool(name: str, tool_input: dict) -> tuple[str, bool]:
    """Run one tool call. Returns (result_text, is_error)."""
    func = TOOL_FUNCTIONS.get(name)
    if func is None:
        return f"ERROR: unknown tool {name}", True
    try:
        result = func(**tool_input)
        result_text = result if isinstance(result, str) else str(result)
        return redact(result_text), result_text.startswith("ERROR:")
    except Exception as exc:  # report errors to the model instead of crashing the loop
        return redact(f"ERROR: {type(exc).__name__}: {exc}"), True
