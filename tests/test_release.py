"""Stage 7: the release check refuses private files, secrets and personal strings."""

import importlib.util

import pytest
from pathlib import Path

spec = importlib.util.spec_from_file_location("check_release", Path(__file__).parents[1] / "release" / "check_release.py")
check_release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_release)


@pytest.fixture
def tree(tmp_path):
    # A subfolder: the test setup keeps its own database in tmp_path itself.
    folder = tmp_path / "tree"
    folder.mkdir()
    return folder


def write(folder: Path, rel: str, text: str = "ok\n") -> None:
    path = folder / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_clean_tree_passes(tree):
    write(tree, "agent/loop.py", "print('hello')\n")
    write(tree, "memory/instructions.example.md")
    assert check_release.check(tree, []) == []


def test_private_files_are_refused(tree):
    for rel in ["watcher.db", "data/decisions.jsonl", "memory/index.md", ".env", ".env.ci",
                "deploy/terraform/terraform.tfstate", "deploy/terraform/terraform.tfvars",
                "release/private-strings.txt"]:
        write(tree, rel)
    problems = check_release.check(tree, [])
    assert len(problems) == 8
    assert all("private file" in p for p in problems)


def test_secret_shapes_are_found_even_when_made_up(tree):
    token = "glpat-" + "A" * 24
    write(tree, "a.py", f'TOKEN = "{token}"\n')
    write(tree, "b.py", 'TOKEN = "glpat-" + "' + "A" * 24 + '"\n')  # built from pieces: not a whole token
    problems = check_release.check(tree, [])
    assert problems == ["a.py:1: looks like a GitLab token"]


def test_private_strings_found_but_never_printed(tree):
    write(tree, "README.md", "server at 203.0.113.9\n")
    problems = check_release.check(tree, ["203.0.113.9"])
    assert problems == ["README.md:1: contains private string #1"]
    assert "203.0.113.9" not in problems[0]


def test_git_folder_is_skipped(tree):
    write(tree, ".git/config", "glpat-" + "B" * 24 + "\n")
    assert check_release.check(tree, []) == []
