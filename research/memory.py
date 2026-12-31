"""Signature memory (Stage 3, layer 1): has this failure happened before in this repo?

Read straight from the decision log, so there is one source of truth and nothing to keep in sync.
Deterministic on purpose: novelty is something we measure the agent against, so the agent must
not decide it.

    new      no earlier episode in this repo has the same error signature
    known    at least one earlier episode has it
    unknown  no signature, or one too generic to mean anything (a bare "exit code 1")

lookup() also builds a short history of those earlier episodes for the agent to read.
"""

import logging
import os
import re

from research.fold import load_records

MAX_EPISODES = 5
HISTORY_CHARS = 600

# Signatures that match almost every failure. Grouping on them would call everything "known".
GENERIC = re.compile(
    r"(process completed with exit code|exit code <num>|exit status <num>|job failed|^error:?$|^failed$)", re.I)

log = logging.getLogger("memory")


def enabled() -> bool:
    """MEMORY_ENABLED=false hides memory from the agent (for with/without comparisons). Novelty is still recorded."""
    return os.getenv("MEMORY_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}


def empty(novelty: str = "unknown") -> dict:
    return {"novelty": novelty, "prior_episodes": 0, "first_seen": None, "matched_episodes": [], "history": ""}


def is_generic(signature: str | None) -> bool:
    return not signature or bool(GENERIC.search(signature.strip()))


def lookup(repo: str, signature: str | None, signature_hash: str | None, episode_id: str,
           records: list[dict] | None = None) -> dict:
    """Return novelty, prior_episodes, first_seen, matched_episodes (newest first, up to 5) and history text.

    Never raises: if the log cannot be read, novelty is 'unknown'.
    """
    if not signature_hash or is_generic(signature):
        return empty("unknown")
    try:
        records = load_records() if records is None else records
        first_detected: dict[str, dict] = {}
        for r in records:
            if (r.get("record_type") == "detected" and r.get("repo") == repo
                    and r.get("error_signature_hash") == signature_hash and r.get("episode_id") != episode_id):
                first_detected.setdefault(r["episode_id"], r)
        if not first_detected:
            return empty("new")

        ordered = sorted(first_detected.values(), key=lambda r: r["ts"], reverse=True)
        matched = [r["episode_id"] for r in ordered[:MAX_EPISODES]]
        first_seen = min(r["ts"] for r in ordered)
        return {
            "novelty": "known",
            "prior_episodes": len(ordered),
            "first_seen": first_seen,
            "matched_episodes": matched,
            "history": history_text(ordered[:MAX_EPISODES], len(ordered), first_seen, records),
        }
    except Exception:
        log.exception("memory lookup failed; novelty recorded as unknown")
        return empty("unknown")


def history_text(detected: list[dict], total: int, first_seen: str, records: list[dict]) -> str:
    """One line per earlier episode: what the agent said, what was proposed, what happened next."""
    latest: dict[tuple[str, str], dict] = {}
    wanted = {r["episode_id"] for r in detected}
    for r in sorted(records, key=lambda r: r["ts"]):
        if r.get("episode_id") in wanted:
            latest[(r["episode_id"], r["record_type"])] = r

    lines = [f"Same error signature seen {total} time(s) before in this repo, first on {first_seen[:10]}."]
    for d in detected:
        ep = d["episode_id"]
        diag = latest.get((ep, "diagnosed"), {})
        prop = latest.get((ep, "proposed"), {})
        dec = latest.get((ep, "decided"), {})
        out = latest.get((ep, "outcome"), {})
        parts = [f"- {d['ts'][:10]} run {d['run_id']}"]
        if diag:
            parts.append(f"diagnosed {diag.get('category', 'unknown')}")
        if prop:
            parts.append(f"proposed {prop.get('action')}")
        if dec and dec.get("decision") not in (None, "not_required"):
            parts.append(f"maintainer {dec['decision']}")
        parts.append(f"next run {out['result']}" if out else "next run not checked")
        lines.append(", ".join(parts))
    text = "\n".join(lines)
    return text if len(text) <= HISTORY_CHARS else text[:HISTORY_CHARS - 3].rstrip() + "..."
