"""The core agent loop.

Usage:
    python -m agent.loop failed_test.log

This is the same loop every agent runs, always-on or not:
    1. Send the conversation and the tool list to Claude.
    2. If Claude asks for a tool, run it and add the result to the conversation.
    3. Repeat until Claude calls report_diagnosis (or we hit a safety limit).

run_agent() returns an AgentResult: the structured diagnosis plus the numbers the
decision log records (turns, tool calls, tokens, latency).
"""

import os
import sys
import time
from dataclasses import dataclass, field

from anthropic import Anthropic
from dotenv import load_dotenv

from agent.prompts import PROMPT_VERSION, SYSTEM_PROMPT
from agent.tools import REPORT_TOOL, active_tool_schemas, render_report, run_tool

load_dotenv()

MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")
MAX_TURNS = 10  # stops a confused agent from looping (and spending) forever


@dataclass
class AgentResult:
    text: str                      # what a human reads
    diagnosis: dict | None         # the report_diagnosis fields, or None if the agent never reported
    model: str = MODEL
    prompt_version: str = PROMPT_VERSION
    turns: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0
    tool_sequence: list[str] = field(default_factory=list)  # tool names in call order, report_diagnosis last
    trace: list = field(default_factory=list)


def run_agent(task: str, client=None, verbose: bool = False) -> AgentResult:
    # Reads ANTHROPIC_API_KEY. The SDK retries connection errors and 429/5xx itself; 4 retries
    # with backoff ride out a short network blip before the worker falls back to 'agent_error'.
    client = client or Anthropic(max_retries=4)
    messages = [{"role": "user", "content": task}]
    result = AgentResult(text="", diagnosis=None)
    started = time.monotonic()

    def done(text: str, diagnosis: dict | None) -> AgentResult:
        result.text, result.diagnosis = text, diagnosis
        result.latency_ms = int((time.monotonic() - started) * 1000)
        if verbose:
            print(f"\n[done in {result.turns} turn(s), {result.input_tokens} input / "
                  f"{result.output_tokens} output tokens]\n")
        return result

    for turn in range(1, MAX_TURNS + 1):
        response = client.messages.create(
            model=MODEL,
            max_tokens=1500,
            system=SYSTEM_PROMPT,
            tools=active_tool_schemas(),
            messages=messages,
        )
        result.turns = turn
        result.input_tokens += response.usage.input_tokens
        result.output_tokens += response.usage.output_tokens

        # Keep Claude's full reply (text and tool requests) in the history.
        messages.append({"role": "assistant", "content": response.content})

        if response.stop_reason != "tool_use":
            # The agent answered in text without calling report_diagnosis.
            answer = "".join(b.text for b in response.content if b.type == "text")
            return done(answer, None)

        # Claude asked for one or more tools. Run each and send all results back together.
        results = []
        for block in response.content:
            if block.type != "tool_use":
                continue
            if verbose:
                print(f"[turn {turn}] tool call: {block.name}({block.input})")
            result.tool_sequence.append(block.name)  # names only: inputs and outputs can hold log text
            if block.name == REPORT_TOOL:
                # The final step: no need to call Claude again.
                return done(render_report(block.input), dict(block.input))
            result.tool_calls += 1
            output, is_error = run_tool(block.name, block.input)
            result.tool_errors += int(is_error)
            results.append({
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": output,
                "is_error": is_error,
            })
        messages.append({"role": "user", "content": results})

    return done(f"Stopped after {MAX_TURNS} turns without a final answer.", None)


def main() -> None:
    if len(sys.argv) != 2:
        print("Usage: python -m agent.loop <log file name in samples/>")
        sys.exit(1)
    task = (
        f"A CI pipeline just failed. The job log is saved as '{sys.argv[1]}'. "
        "Investigate and report."
    )
    print(run_agent(task).text)


if __name__ == "__main__":
    main()
