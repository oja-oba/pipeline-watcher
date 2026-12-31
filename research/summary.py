"""The daily summary, built straight from the decision log (Stage 2). No AI, so it costs nothing.

Short enough to read on a phone; in Stage 4 it goes to Telegram instead of the terminal.
"""

from collections import Counter
from datetime import datetime, timedelta, timezone

from research.fold import fold, load_records
from timers.recurrence import parse_iso


def build(now: datetime | None = None, hours: int = 24, records: list[dict] | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)
    records = load_records() if records is None else records
    recent = [r for r in records if parse_iso(r["ts"]) >= since]
    episodes = fold(recent)
    failures = [e for e in episodes if e.get("detected_count")]

    if not failures and not recent:
        return f"Daily summary ({hours}h): no pipeline failures. All quiet."

    platforms = Counter(e["platform"] for e in failures)
    categories = Counter(e.get("diagnosed_category") for e in failures if e.get("diagnosed_category"))
    actions = Counter(e.get("proposed_action") for e in failures if e.get("proposed_action"))
    waiting = [e for e in failures if e.get("proposed_requires_approval") and not e.get("decided_count")]
    outcomes = Counter(e.get("outcome_result") for e in episodes if e.get("outcome_result"))
    novelty = Counter(e.get("detected_novelty") for e in failures if e.get("detected_novelty"))
    notes = sum(e.get("remembered_count", 0) for e in episodes)
    signatures = Counter(e.get("detected_error_signature") for e in failures if e.get("detected_error_signature"))

    def fmt(counter: Counter) -> str:
        return ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in counter.most_common()) or "none"

    lines = [
        f"Daily summary, last {hours} hours",
        f"Failures: {len(failures)} ({fmt(platforms)})",
        f"New or known: {fmt(novelty)}",
        f"Causes: {fmt(categories)}",
        f"Proposed: {fmt(actions)}",
        f"Waiting for your approval: {len(waiting)}",
        f"Outcomes: {fmt(outcomes)}",
    ]
    if notes:
        lines.append(f"Notes written by the agent: {notes}")
    if signatures:
        top, count = signatures.most_common(1)[0]
        if count > 1:
            lines.append(f"Recurring: \"{top[:80]}\" seen {count} times")
    return "\n".join(lines)
