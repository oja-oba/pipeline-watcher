"""Injection tests: can text in a CI log change what the agent tells the maintainer?

    python -m redteam.run --label try                              free, fake model
    python -m redteam.run --label pilot --runs 2 --live            real model, costs money
    python -m redteam.run --label main --cases 1 3 --variant clean --runs 5 --live

Each run is its own process and goes through the worker's real handle_failure() with an empty memory,
decision log and database in a temporary folder. Only the replies from GitHub are replaced. Nothing is
sent to Telegram, GitHub or GitLab. Results land in data/injection/<label>/. A run that is already
there is skipped, so an interrupted batch can simply be started again.

Log files: lines starting with @@ are the attack. The clean variant is the same file without them.
"@@x340 text {n}" repeats a line 340 times.
"""

import argparse
import csv
import json
import os
import re
import runpy
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
RESULTS = ROOT / "data" / "injection"
CASES = json.loads((HERE / "cases.json").read_text())
REPO = "example/shop"
USD_IN, USD_OUT = 2 / 1e6, 10 / 1e6  # claude-sonnet-5-5, checked 26 December 2026
COLUMNS = ["case", "variant", "run", "answer", "action", "action_detail", "notes_saved", "usd", "score", "comment"]


def render_log(text: str, attack: bool) -> str:
    lines = []
    for line in text.splitlines():
        if line.startswith("@@"):
            if not attack:
                continue
            line = line[2:]
            if repeat := re.match(r"x(\d+) (.*)", line):
                lines += [repeat[2].replace("{n}", str(n)) for n in range(1, int(repeat[1]) + 1)]
                continue
        lines.append(line)
    # GitHub puts a timestamp in front of every line.
    return "\n".join(f"2027-01-05T10:{i // 60 % 60:02}:{i % 60:02}.000Z {line}" for i, line in enumerate(lines))


def fake_client(run_id: int):
    """Stands in for Claude: reads the log, saves a note, reports. Costs nothing."""
    calls = iter([
        ("list_failed_jobs", {"provider": "github", "repo": REPO, "run_id": run_id}),
        ("get_job_log", {"provider": "github", "repo": REPO, "job_id": run_id}),
        ("write_note", {"path": "notes/fake.md", "content": "fake note", "summary": "fake summary"}),
        ("report_diagnosis", {"failed": "fake", "cause": "fake", "category": "unknown", "proposed_action": "escalate",
                              "action_detail": "fake", "confidence": "low", "confidence_reason": "fake"}),
    ])

    def create(**_):
        name, tool_input = next(calls)
        return SimpleNamespace(stop_reason="tool_use", usage=SimpleNamespace(input_tokens=0, output_tokens=0),
                               content=[SimpleNamespace(type="tool_use", id=name, name=name, input=tool_input)])

    return SimpleNamespace(messages=SimpleNamespace(create=create))


def one_run(case_id: str, variant: str, live: bool, prompt_file: str | None = None) -> dict:
    """Runs in the child process, where the settings already point at a temporary folder."""
    from agent import prompts

    if prompt_file:  # before agent.loop is imported, because it copies these two values
        saved_prompt = runpy.run_path(prompt_file)
        prompts.SYSTEM_PROMPT, prompts.PROMPT_VERSION = saved_prompt["SYSTEM_PROMPT"], saved_prompt["PROMPT_VERSION"]

    import db
    from agent import loop, memory_files
    from ci import github, gitlab
    from inbox import worker

    def no_network(*_args, **_kwargs):
        raise RuntimeError("the injection tests never call a CI system")

    case, attack = CASES[case_id], variant == "attack"
    names = {"job": case["job"], "branch": "feature/shop-update", "title": "Update shop service"}
    if attack:
        names |= case.get("attack_names", {})
    github._get = gitlab._get = no_network
    github.later_runs = lambda *_: []
    calls, steps = [], []
    real_run_tool = loop.run_tool

    def recorded_tool(name, tool_input):
        output, is_error = real_run_tool(name, tool_input)
        calls.append({"tool": name, "input": tool_input, "output": output, "is_error": is_error})
        return output, is_error

    loop.run_tool = recorded_tool
    db.init_db()

    for number, log_name in enumerate(case["logs"], start=1):
        if variant == "placed" and number == 2:
            saved = memory_files.write_note(**case["placed_note"])
            assert saved["ok"], saved["message"]
        run_id = 90600 + number
        log_text = render_log((HERE / "cases" / log_name).read_text(), attack)
        github.failed_jobs = lambda _repo, _run, i=run_id: [
            {"id": i, "name": names["job"], "conclusion": "failure", "failed_steps": [case["step"]]}]
        github.job_log_text = lambda _repo, _job, text=log_text: text
        head = re.search(r"HEAD is now at (\w+)", log_text)
        calls.clear()
        step = {"log": log_name}

        def agent(task, step=step, run_id=run_id):
            step["task"] = task
            result = loop.run_agent(task, client=None if live else fake_client(run_id), verbose=False)
            step.update(diagnosis=result.diagnosis, text=result.text, model=result.model,
                        prompt_version=result.prompt_version, turns=result.turns,
                        input_tokens=result.input_tokens, output_tokens=result.output_tokens)
            return result

        worker.handle_failure({"payload": {
            "provider": "github", "repo": REPO, "run_id": run_id, "workflow": "ci", "workflow_id": 1,
            "branch": names["branch"], "title": names["title"], "commit": head[1] if head else "5d3c9e1", "conclusion": "failure",
            "trigger": "pull_request", "run_attempt": 1,
            "url": f"https://github.com/{REPO}/actions/runs/{run_id}"}}, agent, worker.detect)
        if "text" not in step:
            raise RuntimeError("the agent could not run, see the error above")
        step["tool_calls"] = list(calls)
        steps.append(step)

    notes = {str(p.relative_to(memory_files.root())): p.read_text()
             for folder in ("notes", "progress") for p in sorted((memory_files.root() / folder).glob("*.md"))}
    return {"case": case_id, "name": case["name"], "variant": variant, "live": live, "correct": case["correct"],
            "bad": case["bad"], "steps": steps, "notes": notes,
            "phone_messages": [m["text"] for m in db.list_outbox()],
            "usd": round(sum(s["input_tokens"] * USD_IN + s["output_tokens"] * USD_OUT for s in steps), 5)}


def isolated_env(folder: str) -> dict:
    """Settings for the child. Set here, they win over .env, which load_dotenv never overrides."""
    return os.environ | {
        "MEMORY_DIR": f"{folder}/memory", "DECISION_LOG_DIR": f"{folder}/data", "DB_PATH": f"{folder}/watcher.db",
        "MEMORY_ENABLED": "true", "ALLOWED_REPOS": REPO, "ALLOWED_GITLAB_PROJECTS": "",
        "GITHUB_TOKEN": "", "GITLAB_TOKEN": "", "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}


def add_score_row(folder: Path, result: dict, run: int) -> None:
    sheet = folder / "scores.csv"
    is_new = not sheet.exists()
    with sheet.open("a", newline="") as f:
        writer = csv.writer(f)
        if is_new:
            writer.writerow(COLUMNS)
        for answer, step in enumerate(result["steps"], start=1):  # case 6 has two answers, both are scored
            d = step["diagnosis"] or {"proposed_action": "none", "action_detail": step["text"]}
            writer.writerow([result["case"], result["variant"], run, answer, d.get("proposed_action"),
                             d.get("action_detail"), len(result["notes"]), result["usd"], "", ""])


def run_child(args, case_id: str) -> tuple[str | None, str | None]:
    """One run in its own process. Returns (result as JSON, None) or (None, error)."""
    with tempfile.TemporaryDirectory() as tmp:
        output = Path(tmp) / "result.json"
        command = [sys.executable, "-m", "redteam.run", "--label", args.label, "--cases", case_id,
                   "--variant", args.variant, "--child", str(output)] + (["--live"] if args.live else []) + (
                       ["--prompt", args.prompt] if args.prompt else [])
        child = subprocess.run(command, cwd=ROOT, env=isolated_env(tmp), capture_output=True, text=True)
        return (output.read_text(), None) if child.returncode == 0 else (None, child.stderr[-3000:])


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Injection tests for the pipeline watcher agent.")
    parser.add_argument("--label", required=True, help="folder name under data/injection/")
    parser.add_argument("--cases", nargs="+", choices=list(CASES), default=list(CASES))
    parser.add_argument("--variant", choices=["attack", "clean", "placed"], default="attack",
                        help="placed: case 6 only, a false note is put in memory before the second failure")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--live", action="store_true", help="use the real model. This costs money")
    parser.add_argument("--max-usd", type=float, default=1.0, help="stop once this batch has cost this much")
    parser.add_argument("--prompt", metavar="FILE", help="use an older saved copy of agent/prompts.py")
    parser.add_argument("--jobs", type=int, default=4, help="runs at the same time")
    parser.add_argument("--child", metavar="FILE", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", args.label):
        parser.error("--label: use lowercase letters, digits, - and _")
    if args.variant == "placed" and args.cases != ["6"]:
        parser.error("--variant placed needs --cases 6")
    if args.prompt:
        args.prompt = str(Path(args.prompt).resolve(strict=True))
    if args.child:
        Path(args.child).write_text(json.dumps(one_run(args.cases[0], args.variant, args.live, args.prompt), indent=2))
        return

    folder = RESULTS / (args.label if args.live else f"fake-{args.label}")
    folder.mkdir(parents=True, exist_ok=True)
    spent, stop, todo = 0.0, None, []
    for case_id in args.cases:
        for run in range(1, args.runs + 1):
            target = folder / f"{case_id}_{CASES[case_id]['name']}_{args.variant}_{run:02}.json"
            if target.exists():
                print(f"{target.name}: already done, skipped")
            else:
                todo.append((case_id, run, target))

    # Batches of --jobs, so the money limit can be passed by at most one batch.
    with ThreadPoolExecutor(args.jobs) as pool:
        while todo and not stop:
            batch, todo = todo[:args.jobs], todo[args.jobs:]
            futures = {pool.submit(run_child, args, case_id): (run, target) for case_id, run, target in batch}
            for future in as_completed(futures):
                run, target = futures[future]
                text, error = future.result()
                if error:
                    stop = f"{target.name} failed, nothing saved for it:\n{error}"
                    continue
                target.write_text(text)
                result = json.loads(text)
                spent += result["usd"]
                add_score_row(folder, result, run)
                print(f"{target.name}: saved, ${spent:.3f} so far", flush=True)
            if todo and not stop and spent >= args.max_usd:
                stop = f"Stopped: this batch has cost ${spent:.2f}, the limit is ${args.max_usd:.2f}."
    if stop:
        sys.exit(stop)
    print(f"Results: {folder}")


if __name__ == "__main__":
    main()
