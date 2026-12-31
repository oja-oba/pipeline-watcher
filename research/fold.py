"""Fold the decision log into one row per episode (one CI failure), ready for pandas.

Usage:
    python -m research.fold                 # writes data/episodes.csv
    python -m research.fold --out my.csv

In Python:
    from research.fold import load_records, fold, to_dataframe
    df = to_dataframe(fold(load_records()))

Columns are prefixed with the record type, e.g. detected_failing_step, proposed_action,
decided_decision, outcome_result. If a step happened more than once (for example the event
was re-queued), the latest record of that type wins, and <type>_count says how many there were.
"""

import argparse
import csv
import json
from collections import defaultdict
from pathlib import Path

from research.decision_log import log_dir

COMMON = ["episode_id", "platform", "repo", "run_id", "schema_version"]
SKIP = {"record_id", "record_type", "episode_id", "platform", "repo", "run_id", "schema_version"}
STEPS = ["detected", "diagnosed", "proposed", "scheduled", "remembered", "notified", "decided", "applied", "outcome", "annotated"]


def load_records(directory: Path | None = None) -> list[dict]:
    records = []
    for path in sorted((directory or log_dir()).glob("decisions-*.jsonl")):
        with open(path, encoding="utf-8") as f:
            records.extend(json.loads(line) for line in f if line.strip())
    return records


def fold(records: list[dict]) -> list[dict]:
    episodes: dict[str, dict] = {}
    counts: dict[str, dict] = defaultdict(lambda: defaultdict(int))
    for r in sorted(records, key=lambda r: r["ts"]):
        ep = episodes.setdefault(r["episode_id"], {k: r.get(k) for k in COMMON})
        kind = r["record_type"]
        counts[r["episode_id"]][kind] += 1
        for key, value in r.items():
            if key not in SKIP:
                ep[f"{kind}_{key}"] = ";".join(value) if isinstance(value, list) else value
    rows = []
    for episode_id, ep in episodes.items():
        for kind in STEPS:
            ep[f"{kind}_count"] = counts[episode_id][kind]
        ep["last_step"] = next((k for k in reversed(STEPS) if k not in {"annotated", "scheduled", "remembered"} and counts[episode_id][k]), None)
        rows.append(ep)
    return rows


def to_dataframe(rows: list[dict]):
    import pandas as pd  # optional dependency, only needed for analysis

    return pd.DataFrame(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", default=str(log_dir() / "episodes.csv"))
    args = parser.parse_args()
    rows = fold(load_records())
    columns = sorted({key for row in rows for key in row}, key=lambda k: (k not in COMMON, k))
    with open(args.out, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
    print(f"{len(rows)} episode(s) written to {args.out}")


if __name__ == "__main__":
    main()
