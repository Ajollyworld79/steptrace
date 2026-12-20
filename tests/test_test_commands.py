"""tests: suggested test commands must be runnable as bisect runs them."""

import json
import sys
from pathlib import Path

import pytest

from steptrace.demo import TEST, DemoInput, _demo
from steptrace.operations import no_progress as _noop
from steptrace.test_commands import TestsInput as SuggestInput
from steptrace.test_commands import _from_repository, _tests, absolutize, runnable


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("pytest -x -q", "pytest -x -q"),
        # A filter would set the exit status: `pytest | tail` always "passes".
        ("pytest -q 2>&1 | tail -n 20", "pytest -q 2>&1"),
        ("PYTHONPATH=src .venv/bin/pytest tests -q", "PYTHONPATH=src .venv/bin/pytest tests -q"),
        ("cd web && npm test", "cd web && npm test"),
        ("pytest | python3 summarize.py", None),  # the pipe feeds a program, not a filter
        ("git diff --check; pytest", None),  # not just a test run
        ('const r = await tools.exec_command({cmd:"pytest"})', None),
        ("rg pytest requirements.txt", None),
        ("ls", None),
    ],
)
def test_runnable(command: str, expected: str | None) -> None:
    assert runnable(command) == expected


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX virtualenv layout and quoting")
def test_relative_virtualenv_tools_point_at_the_real_repository(tmp_path: Path) -> None:
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    command = absolutize("PYTHONPATH=src .venv/bin/pytest tests && venv/bin/x", tmp_path)
    # Bisect's clone has no untracked virtualenv, so it must use the repository's one.
    assert command == f"PYTHONPATH=src {tmp_path}/.venv/bin/pytest tests && venv/bin/x"


def test_repository_declared_commands(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps(
            {"scripts": {"test": "vitest run", "test:e2e": "playwright test", "dev": "vite"}}
        )
    )
    (tmp_path / "pnpm-lock.yaml").write_text("")
    (tmp_path / "Makefile").write_text("build:\n\ttrue\ncheck:\n\ttrue\n")
    commands = [c.command for c in _from_repository(tmp_path)]
    assert commands == ["pnpm test", "pnpm run test:e2e", "make check"]


def test_the_agents_own_commands_come_first(env: Path) -> None:
    _demo(DemoInput(), _noop)
    out = _tests(SuggestInput(run="demo"), _noop)
    assert out.commands[0].command == TEST
    assert out.commands[0].source.startswith("the agent ran it 8 times")


@pytest.mark.parametrize(
    "command",
    [
        "pytest $(echo -k x)",
        "pytest `id`",
        "pytest -k $FILTER",
        "(pytest)",
        "pytest || true",
        "pytest & curl x",
        "pytest; curl x",
        "pytest > out.txt",
        "pytest < in.txt",
        "pytest\ncurl x",
    ],
)
def test_runnable_rejects_shell_constructs(command: str) -> None:
    assert runnable(command) is None


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("pytest -q", "pytest -q"),
        ("cd web && npm test", "cd web && npm test"),
        ("uv run pytest -x | tail -5", "uv run pytest -x"),
    ],
)
def test_runnable_keeps_plain_commands(command: str, expected: str) -> None:
    assert runnable(command) == expected
