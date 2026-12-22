import os
from pathlib import Path

import pytest
from pydantic import BaseModel, Field

from steptrace.bisect import Workdir
from steptrace.operations import Operation, OperationError, OperationRegistry, Progress


class EchoInput(BaseModel):
    text: str = Field(description="Text to echo.")
    times: int = 1
    shout: bool = False
    suffix: str | None = None


class EchoOutput(BaseModel):
    result: str


def _echo(args: EchoInput, progress: Progress) -> EchoOutput:
    if args.times < 1:
        raise OperationError("times must be at least 1")
    word = args.text.upper() if args.shout else args.text
    return EchoOutput(result=" ".join([word] * args.times) + (args.suffix or ""))


echo_op = Operation(
    name="echo",
    summary="Echo text.",
    input_model=EchoInput,
    output_model=EchoOutput,
    run=_echo,
)


@pytest.fixture(autouse=True)
def _plain_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ignores the machine's git config (Git for Windows sets `core.autocrlf=true`), so
    tests behave the same on every platform. Tests that need a setting set it per repo."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture(autouse=True)
def _no_bisect_wait(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Bisect waits up to a second per state for build caches; only tests marked
    `build_cache` use a cache that needs it."""
    if request.node.get_closest_marker("build_cache") is None:
        monkeypatch.setattr(Workdir, "_wait_for_new_second", lambda self: None)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Points steptrace at empty agent-log and home directories under tmp_path."""
    monkeypatch.setenv("STEPTRACE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("STEPTRACE_CLAUDE_PROJECTS", str(tmp_path / "claude" / "projects"))
    monkeypatch.setenv("STEPTRACE_CODEX_SESSIONS", str(tmp_path / "codex" / "sessions"))
    monkeypatch.setenv("STEPTRACE_OMP_SESSIONS", str(tmp_path / "omp" / "sessions"))
    monkeypatch.setenv("STEPTRACE_PI_SESSIONS", str(tmp_path / "pi" / "sessions"))
    monkeypatch.setenv("STEPTRACE_COPILOT_SESSIONS", str(tmp_path / "vscode" / "workspaceStorage"))
    cli_sessions = tmp_path / "copilot" / "session-state"
    monkeypatch.setenv("STEPTRACE_COPILOT_CLI_SESSIONS", str(cli_sessions))
    monkeypatch.setenv("STEPTRACE_GEMINI_SESSIONS", str(tmp_path / "gemini" / "tmp"))
    monkeypatch.setenv("STEPTRACE_ANTIGRAVITY_SESSIONS", str(tmp_path / "antigravity" / "brain"))
    monkeypatch.setenv("STEPTRACE_REPO_SEARCH", str(tmp_path / "moved"))
    return tmp_path


@pytest.fixture
def registry() -> OperationRegistry:
    reg = OperationRegistry()
    reg.add(echo_op)
    return reg
