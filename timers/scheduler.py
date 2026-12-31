"""The scheduler: finds due timers and drops an event into the inbox for each (Stage 2).

A timer never runs anything itself. It only turns into an inbox event, so the worker stays
the single place where work happens, and a crash never loses a timer.

The worker calls tick() every SCHEDULER_SECONDS, so you need no extra terminal. For
production it can run on its own:  python -m timers.scheduler run

Other commands:
    python -m timers.scheduler list            show pending timers
    python -m timers.scheduler test-summary    fire a daily summary within the next tick
"""

import argparse
import logging
import os
import time
from datetime import datetime, timezone

import db
from timers.recurrence import next_occurrence, parse_iso, to_iso

SCHEDULER_SECONDS = int(os.getenv("SCHEDULER_SECONDS", "30"))
DAILY_SUMMARY_AT = os.getenv("DAILY_SUMMARY_AT", "daily@08:00")

log = logging.getLogger("scheduler")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def ensure_default_schedules(now: datetime | None = None) -> None:
    """Create the daily summary schedule once. Safe to call on every start."""
    now = now or now_utc()
    if db.add_timer("schedule", "daily_summary", to_iso(next_occurrence(DAILY_SUMMARY_AT, now)), {},
                    recurrence=DAILY_SUMMARY_AT, dedup_key="schedule:daily_summary"):
        log.info("created the daily summary schedule (%s)", DAILY_SUMMARY_AT)


def tick(now: datetime | None = None) -> int:
    """Fire every due timer. Returns how many fired."""
    now = now or now_utc()
    fired = 0
    for timer in db.due_timers(to_iso(now)):
        # The source_id includes the due time, so a crash between these two steps can never
        # create the same event twice: the inbox ignores the duplicate.
        db.insert_event("timer", f"timer-{timer['id']}-{timer['due_at']}", "timer", {
            "timer_id": timer["id"],
            "purpose": timer["purpose"],
            "due_at": timer["due_at"],
            "data": timer["payload"],
        })
        next_due = None
        if timer["kind"] == "schedule":
            next_due = to_iso(next_occurrence(timer["recurrence"], max(now, parse_iso(timer["due_at"]))))
        db.fire_timer(timer["id"], next_due)
        log.info("timer %s fired: %s", timer["id"], timer["purpose"])
        fired += 1
    return fired


def main() -> None:
    from dotenv import load_dotenv

    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["run", "list", "test-summary"])
    args = parser.parse_args()
    db.init_db()
    if args.command == "list":
        for t in db.list_timers():
            print(f"#{t['id']:<4} {t['due_at']}  {t['kind']:<9} {t['purpose']:<16} {t['recurrence'] or ''}")
    elif args.command == "test-summary":
        db.add_timer("follow_up", "daily_summary", to_iso(now_utc()), {"test": True})
        print("A test summary will fire on the next tick (within 30 seconds if the worker is running).")
    else:
        ensure_default_schedules()
        while True:
            tick()
            time.sleep(SCHEDULER_SECONDS)


if __name__ == "__main__":
    main()
