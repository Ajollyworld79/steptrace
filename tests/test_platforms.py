"""Behaviour that depends on the platform: line endings in checkouts and Windows paths."""

from pathlib import Path

from steptrace.adapters.text import display_path
from steptrace.gitrepo import Repo
from tests.gitutil import git, make_repo

FILES = {
    "plain.txt": "a\nb\n",
    "with space.txt": "c\nd\n",
    ".gitattributes": "with?space.txt eol=crlf\n",
}


def test_base_files_are_read_as_stored_by_default(tmp_path: Path) -> None:
    commit = make_repo(tmp_path / "r", FILES)
    got = Repo(tmp_path / "r").read_files(commit, ["plain.txt", "missing.txt"])
    assert got == {"plain.txt": b"a\nb\n", "missing.txt": None}


def test_eol_attributes_give_the_checked_out_line_endings(tmp_path: Path) -> None:
    commit = make_repo(tmp_path / "r", FILES)
    got = Repo(tmp_path / "r").read_files(commit, ["plain.txt", "with space.txt"])
    assert got == {"plain.txt": b"a\nb\n", "with space.txt": b"c\r\nd\r\n"}


def test_autocrlf_gives_crlf_like_a_windows_checkout(tmp_path: Path) -> None:
    """Git for Windows checks text files out with CRLF, and the agent edits those files."""
    commit = make_repo(tmp_path / "r", FILES)
    git(tmp_path / "r", "config", "core.autocrlf", "true")
    got = Repo(tmp_path / "r").read_files(commit, ["plain.txt", "missing.txt"])
    assert got == {"plain.txt": b"a\r\nb\r\n", "missing.txt": None}


def test_diff_headers_are_relative_with_either_separator() -> None:
    assert display_path("C:\\proj\\src\\a.py", "C:\\proj") == "src\\a.py"
    assert display_path("/proj/src/a.py", "/proj/") == "src/a.py"
    assert display_path("/project/a.py", "/proj") == "/project/a.py"
