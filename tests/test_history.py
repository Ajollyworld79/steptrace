"""history: one file's changes from commits and sessions, in one list."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from steptrace.cli import build_cli
from steptrace.history import HistoryInput, HistoryOutput, _history
from steptrace.operations import OperationError, default_registry, no_progress
from tests.fixtures import write_claude_session, write_codex_session
from tests.gitutil import git, make_repo


@pytest.fixture
def repo(env: Path) -> Path:
    repo = env / "proj"
    write_codex_session(env / "codex", cwd=str(repo), commit=make_repo(repo))
    write_claude_session(env / "claude" / "projects", cwd=str(repo))
    return repo


def history(repo: Path, file: str, **kwargs: object) -> HistoryOutput:
    return _history(HistoryInput(file=file, repo=str(repo), **kwargs), no_progress)


def test_commits_and_sessions_newest_first(repo: Path) -> None:
    (repo / "a.py").write_text("z\n")
    git(repo, "commit", "-qam", "by hand", date="2026-12-05T12:00:00Z")

    out = history(repo, "a.py")

    assert [(c.kind, c.text, c.added, c.removed) for c in out.changes] == [
        ("commit", "by hand", 1, 1),
        ("session", "Add a feature", 1, 1),
        ("commit", "base", 1, 0),
    ]
    session = out.changes[1]
    assert (session.agent, session.steps, session.title) == ("codex", [3], "Feature work")


def test_a_deleted_file_and_one_nobody_committed(repo: Path) -> None:
    (repo / "c.py").unlink()
    assert [c.kind for c in history(repo, "c.py").changes] == ["session", "commit"]
    assert [c.kind for c in history(repo, "b.py").changes] == ["session"]


def test_follows_a_renamed_file(repo: Path) -> None:
    git(repo, "mv", "a.py", "renamed.py")
    git(repo, "commit", "-qm", "rename", date="2026-12-05T12:00:00Z")

    out = history(repo, "renamed.py")

    assert out.names == ["renamed.py", "a.py"]
    assert [c.text for c in out.changes] == ["rename", "Add a feature", "base"]


def test_another_project_of_the_same_name_is_left_out(env: Path) -> None:
    gone = env / "elsewhere" / "proj"
    write_codex_session(env / "codex", cwd=str(gone), commit="abcdef1234567890")
    make_repo(env / "proj")
    assert [c.kind for c in history(env / "proj", "a.py").changes] == ["commit"]


def test_limit_and_unknown_files(repo: Path) -> None:
    out = history(repo, "a.py", limit=1)
    assert (len(out.changes), out.total) == (1, 2)
    with pytest.raises(OperationError, match="No commit or session"):
        history(repo, "nothing.py")
    for outside in ("../other.py", ".", "/etc/hosts"):
        with pytest.raises(OperationError, match="is not a file in"):
            history(repo, outside)


def test_cli_shows_the_id_to_look_further_with(repo: Path) -> None:
    result = CliRunner().invoke(
        build_cli(default_registry()), ["history", "a.py", "--repo", str(repo)]
    )
    assert result.exit_code == 0
    assert "22222222" in result.stdout
    assert "#3" in result.stdout
