"""File memory (Stage 3, layer 2): notes the agent keeps for its future self, as the article describes.

    memory/
      instructions.md   your standing rules. Loaded every run. The agent can read but never write it.
      index.md          one line per note. Loaded every run. Kept by this code from each note's summary.
      reported.md       what has already been sent to you (filled by the outbox from Stage 4).
      notes/            lasting knowledge, e.g. notes/flaky-tests.md
      progress/         working notes for a failure still being followed up

Notes are written from untrusted logs, so a poisoned note could persist and steer later runs.
The guards: writes only under notes/ and progress/, simple file names, redaction, size caps,
a few writes per failure, and a 'remembered' decision record for every write.
"""

import os
import re
from pathlib import Path

from research.redact import clip, redact

EXAMPLE = Path(__file__).resolve().parent.parent / "memory" / "instructions.example.md"
WRITABLE = re.compile(r"^(notes|progress)/[a-z0-9][a-z0-9_-]{0,60}\.md$")
TOP_FILES = ("instructions.md", "index.md", "reported.md")
MAX_WRITE_CHARS = 4000       # one write
MAX_FILE_CHARS = 20000       # one note
MAX_NOTES = 50               # notes/ and progress/ together
WRITES_PER_EPISODE = 3
LOAD_CHARS = 3000            # per file loaded into every run

INDEX_HEADER = "# Memory index\n\nOne line per note, kept by the watcher. Open a note with read_note.\n\n"
REPORTED_HEADER = "# Reported\n\nWhat has already been sent to the maintainer. Filled by the outbox from Stage 4.\n\n"

_writes: dict[str, int] = {}  # episode_id -> writes so far, for this worker process


def root() -> Path:
    return Path(os.getenv("MEMORY_DIR", "memory"))


def ensure() -> Path:
    """Create the folder and starter files if missing. Safe to call on every start."""
    base = root()
    (base / "notes").mkdir(parents=True, exist_ok=True)
    (base / "progress").mkdir(parents=True, exist_ok=True)
    if not (base / "instructions.md").exists():
        text = EXAMPLE.read_text() if EXAMPLE.exists() else "# Standing instructions\n\n(none yet)\n"
        (base / "instructions.md").write_text(text)
    if not (base / "index.md").exists():
        (base / "index.md").write_text(INDEX_HEADER)
    if not (base / "reported.md").exists():
        (base / "reported.md").write_text(REPORTED_HEADER)
    return base


def _read(path: Path) -> str:
    return path.read_text(errors="replace") if path.exists() else ""


def startup_context() -> str:
    """What every run sees: instructions, the note index, and what has been reported."""
    base = ensure()
    parts = []
    for name in TOP_FILES:
        text = _read(base / name).strip()
        if len(text) > LOAD_CHARS:
            text = text[:LOAD_CHARS] + "\n[...cut; open the file with read_note for the rest]"
        parts.append(f"--- memory/{name} ---\n{text}")
    return "\n\n".join(parts)


def _resolve(path: str) -> Path | None:
    """Map a note path to a real file inside memory/, or None if it points anywhere else."""
    clean = path.strip().removeprefix("memory/")
    if clean not in TOP_FILES and not WRITABLE.match(clean):
        return None
    base = root().resolve()
    target = (base / clean).resolve()
    return target if base in target.parents else None


def read_note(path: str) -> str:
    target = _resolve(path)
    if target is None:
        return ("ERROR: you can read instructions.md, index.md, reported.md, or notes/<name>.md and "
                "progress/<name>.md (lowercase letters, digits, - and _).")
    if not target.exists():
        return f"ERROR: {path} does not exist. The index lists the notes that do."
    return _read(target)


def write_note(path: str, content: str, summary: str, mode: str = "replace", episode_id: str | None = None) -> dict:
    """Write one note. Returns {"ok": bool, "message": str, plus record fields when ok}."""
    clean = path.strip().removeprefix("memory/")
    if not WRITABLE.match(clean):
        return {"ok": False, "message": "ERROR: you can only write notes/<name>.md or progress/<name>.md "
                                        "(lowercase letters, digits, - and _). instructions.md is the maintainer's."}
    if mode not in ("replace", "append"):
        return {"ok": False, "message": "ERROR: mode must be 'replace' or 'append'."}
    if episode_id is not None and _writes.get(episode_id, 0) >= WRITES_PER_EPISODE:
        return {"ok": False, "message": f"ERROR: at most {WRITES_PER_EPISODE} note writes per failure."}

    base = ensure()
    target = _resolve(clean)
    if target is None:
        return {"ok": False, "message": "ERROR: that path is outside the memory folder."}
    existing_notes = list((base / "notes").glob("*.md")) + list((base / "progress").glob("*.md"))
    if not target.exists() and len(existing_notes) >= MAX_NOTES:
        return {"ok": False, "message": f"ERROR: memory already holds {MAX_NOTES} notes. Update an existing one."}

    text = clip(redact(content), MAX_WRITE_CHARS, None)
    summary_line = clip(redact(summary), 150, 1) or "(no summary)"
    new_text = (_read(target).rstrip() + "\n\n" + text) if mode == "append" and target.exists() else text
    if len(new_text) > MAX_FILE_CHARS:
        return {"ok": False, "message": f"ERROR: {clean} would exceed {MAX_FILE_CHARS} characters. "
                                        "Rewrite it shorter with mode 'replace'."}
    target.write_text(new_text.rstrip() + "\n")
    _update_index(base, clean, summary_line)
    if episode_id is not None:
        _writes[episode_id] = _writes.get(episode_id, 0) + 1
    return {"ok": True, "message": f"Saved {clean} ({len(new_text)} characters) and updated the index.",
            "note_path": clean, "write_mode": mode, "chars_written": len(text), "note_summary": summary_line}


def _update_index(base: Path, path: str, summary: str) -> None:
    index = base / "index.md"
    lines = _read(index).splitlines() or INDEX_HEADER.rstrip().splitlines()
    entry = f"- {path}: {summary}"
    for i, line in enumerate(lines):
        if line.startswith(f"- {path}:"):
            lines[i] = entry
            break
    else:
        lines.append(entry)
    index.write_text("\n".join(lines).rstrip() + "\n")
