"""Where sessions are read from: the agents' own folder settings, and added folders."""

from pathlib import Path

import pytest

from steptrace.folders import FoldersInput, _folders
from steptrace.operations import OperationError
from steptrace.operations import no_progress as _noop
from steptrace.run_ops import LsInput, _ls
from tests.fixtures import write_claude_session, write_codex_session

AGENT_SETTINGS = (
    "STEPTRACE_CLAUDE_PROJECTS",
    "STEPTRACE_CODEX_SESSIONS",
    "STEPTRACE_OMP_SESSIONS",
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
    "PI_CODING_AGENT_DIR",
    "PI_CODING_AGENT_SESSION_DIR",
    "PI_CONFIG_DIR",
    "XDG_CONFIG_HOME",
)


@pytest.fixture
def user_home(env: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home folder of its own, and none of the settings that move agent folders."""
    for name in AGENT_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    home = env / "user"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


def test_folders_moved_with_the_agents_own_settings_are_read(
    env: Path, user_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(env / "claude-work"))
    monkeypatch.setenv("CODEX_HOME", str(env / "codex-home"))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(env / "pi"))
    write_claude_session(env / "claude-work" / "projects")
    write_codex_session(env / "codex-home")

    assert {r.agent for r in _ls(LsInput(), _noop).runs} == {"claude-code", "codex"}
    sources = {(f.agent, Path(f.path)): f.source for f in _folders(FoldersInput(), _noop).folders}
    assert sources[("omp", env / "pi" / "sessions")] == "PI_CODING_AGENT_DIR"


def test_sessions_from_before_a_move_are_still_read(
    env: Path, user_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(env / "codex-home"))
    write_codex_session(user_home / ".codex")
    # Codex moves archived sessions, flat, into archived_sessions.
    archived = write_codex_session(env / "elsewhere", session_id="2" * 32)
    (env / "codex-home" / "archived_sessions").mkdir(parents=True)
    archived.rename(env / "codex-home" / "archived_sessions" / archived.name)

    assert len(_ls(LsInput(), _noop).runs) == 2


def test_an_added_folder_is_read_until_removed(env: Path) -> None:
    write_codex_session(env / "elsewhere")
    out = _folders(FoldersInput(agent="codex", add=str(env / "elsewhere")), _noop)

    # The agent's own folder was given; its sessions subfolder is what gets read.
    added = [f for f in out.folders if f.source == "added"]
    assert [Path(f.path) for f in added] == [(env / "elsewhere" / "sessions").resolve()]
    assert added[0].logs == 1
    assert [r.agent for r in _ls(LsInput(), _noop).runs] == ["codex"]

    again = _folders(FoldersInput(agent="codex", add=str(env / "elsewhere" / "sessions")), _noop)
    assert "already read" in (again.message or "")

    _folders(FoldersInput(remove=added[0].path), _noop)
    assert _ls(LsInput(), _noop).runs == []


def test_only_added_folders_can_be_removed(env: Path) -> None:
    with pytest.raises(OperationError, match="not an added folder"):
        _folders(FoldersInput(remove=str(env / "codex" / "sessions")), _noop)
    with pytest.raises(OperationError, match="full path"):
        _folders(FoldersInput(agent="codex", add="sessions"), _noop)
    with pytest.raises(OperationError, match="Choose the agent"):
        _folders(FoldersInput(add=str(env)), _noop)
