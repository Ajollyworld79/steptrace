"""Real git repositories for tests that rebuild files."""

import os
import subprocess
from pathlib import Path

BASE_FILES = {"parser.py": "a\nb\n", "a.py": "x\n", "c.py": "old\n", "d.py": "d\n"}
"""Matches the fixture sessions: Claude edits parser.py; Codex patches a.py, deletes c.py
and moves d.py."""


def git(repo: Path, *args: str, date: str = "2026-11-30T12:00:00Z") -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_DATE": date,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@x",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@x",
    }
    out = subprocess.run(["git", "-C", str(repo), *args], env=env, capture_output=True, check=True)
    return out.stdout.decode().strip()


def make_repo(path: Path, files: dict[str, str] = BASE_FILES) -> str:
    """Creates a repository with one commit (dated before the fixture sessions)."""
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    for name, content in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(content, encoding="utf-8", newline="")
    git(path, "add", ".")
    git(path, "commit", "-q", "-m", "base")
    return git(path, "rev-parse", "HEAD")
