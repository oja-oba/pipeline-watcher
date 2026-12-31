"""Check a folder before it is published: no private files, no secrets, no personal details.

    python release/check_release.py <folder>

Fails (exit code 1) and lists every problem when:
  * a file that must stay private is present (the database, memory, decision logs,
    red-team results, Terraform state or settings, any real .env file);
  * a file contains something shaped like a secret (API keys, CI tokens, a Telegram bot token,
    AWS keys, private keys), made-up ones included: GitHub's push protection refuses those too,
    so tests build made-up tokens from two pieces ("glpat-" + "FAKE...");
  * a file contains one of your own private strings, listed one per line in
    release/private-strings.txt. That file never ships: it holds the very things the check looks for.
"""

import re
import sys
from fnmatch import fnmatch
from pathlib import Path

PRIVATE_LIST = Path(__file__).with_name("private-strings.txt")

FORBIDDEN_PATHS = [
    "watcher.yaml", "*.db", "*.db-*", "*.lock", "data/*", "memory/*", ".env", ".env.ci", "*.tfstate", "*.tfstate.*",
    "*terraform.tfvars", "*.terraform/*", "*.terraform.lock.hcl", "release/private-strings.txt",
    "*__pycache__/*", "*.pyc", ".pytest_cache/*", ".venv/*", ".github/modernize/*",
]
ALLOWED_INSIDE_FORBIDDEN = ["memory/instructions.example.md"]

SECRET_PATTERNS = {
    "Anthropic API key": r"sk-ant-[A-Za-z0-9_-]{20,}",
    "GitHub token": r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{40,}",
    "GitLab token": r"\bglpat-[A-Za-z0-9_-]{20,}",
    "Telegram bot token": r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b",
    "AWS access key": r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b",
    "private key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
}


def private_strings() -> list[str]:
    if not PRIVATE_LIST.is_file():
        return []
    lines = (line.strip() for line in PRIVATE_LIST.read_text().splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def forbidden(rel: str) -> bool:
    if rel in ALLOWED_INSIDE_FORBIDDEN:
        return False
    return any(fnmatch(rel, pattern) for pattern in FORBIDDEN_PATHS)


def check(folder: Path, mine: list[str]) -> list[str]:
    problems = []
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        rel = path.relative_to(folder).as_posix()
        if rel.startswith(".git/"):
            continue
        if forbidden(rel):
            problems.append(f"{rel}: private file, must not be published")
            continue
        try:
            text = path.read_text()
        except (UnicodeDecodeError, OSError):
            problems.append(f"{rel}: not readable as text, check it by hand")
            continue
        for number, line in enumerate(text.splitlines(), 1):
            for name, pattern in SECRET_PATTERNS.items():
                if re.search(pattern, line):
                    problems.append(f"{rel}:{number}: looks like a {name}")
            lowered = line.lower()
            for item in mine:
                if item.lower() in lowered:
                    # Never print the private string itself: CI logs are public.
                    problems.append(f"{rel}:{number}: contains private string #{mine.index(item) + 1}")
    return problems


def main(argv: list[str]) -> int:
    if len(argv) != 2 or not Path(argv[1]).is_dir():
        print(__doc__)
        return 2
    mine = private_strings()
    problems = check(Path(argv[1]), mine)
    for problem in problems:
        print(problem)
    note = f", {len(mine)} private strings checked" if mine else " (no private-strings.txt found: secrets only)"
    print(f"release check: {len(problems)} problem(s){note}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
