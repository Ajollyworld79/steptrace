import io
import json
import os
from pathlib import Path

import click
import pytest
from rich.console import Console
from typer.testing import CliRunner

from steptrace import store
from steptrace.cli import build_cli
from steptrace.model import Run, RunSummary
from steptrace.operations import OperationError, default_registry
from steptrace.operations import no_progress as _noop
from steptrace.run_ops import LsInput, LsOutput, ShowInput, StepInput, _ls, _render_ls, _show, _step
from tests.fixtures import CLAUDE_SESSION, CODEX_SESSION, write_claude_session, write_codex_session


def test_ls_keeps_the_id_on_a_narrow_terminal() -> None:
    run = RunSummary(
        id="codex:12345678-0000", agent="codex", session_id="12345678-0000", short_id="12345678",
        source_path="/x", size_bytes=2048, title="long title " * 30, cwd="/tmp/some-project",
    )  # fmt: skip
    console = Console(width=80, file=io.StringIO())
    console.print(_render_ls(LsOutput(runs=[run], total=1)))
    line = console.file.getvalue().splitlines()[1]  # type: ignore[attr-defined]
    assert line.split()[:2] == ["12345678", "codex"]
    assert "2.0 KB" in line
    assert "long title" in line


@pytest.fixture(autouse=True)
def sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    claude = write_claude_session(tmp_path / "projects")
    codex = write_codex_session(tmp_path / "codex")
    for variable in store.OVERRIDES.values():  # no agent's real folder leaks in
        monkeypatch.setenv(variable, str(tmp_path / "empty" / variable))
    monkeypatch.setenv("STEPTRACE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("STEPTRACE_CLAUDE_PROJECTS", str(tmp_path / "projects"))
    monkeypatch.setenv("STEPTRACE_CODEX_SESSIONS", str(tmp_path / "codex" / "sessions"))
    monkeypatch.setenv("STEPTRACE_OMP_SESSIONS", str(tmp_path / "omp" / "sessions"))
    return {"claude": claude, "codex": codex}


def test_ls_newest_first_with_filters() -> None:
    out = _ls(LsInput(), _noop)
    assert [r.id for r in out.runs] == [f"codex:{CODEX_SESSION}", f"claude-code:{CLAUDE_SESSION}"]
    assert _ls(LsInput(agent="claude-code"), _noop).total == 1
    assert _ls(LsInput(project="nowhere"), _noop).total == 0
    limited = _ls(LsInput(limit=1), _noop)
    assert (len(limited.runs), limited.total) == (1, 2)


def test_resolve_latest_prefix_and_errors() -> None:
    settings = store.Settings.from_env()
    assert store.resolve(settings, "latest").agent == "codex"
    assert store.resolve(settings, "1111").agent == "claude-code"
    assert store.resolve(settings, f"codex:{CODEX_SESSION}").agent == "codex"
    with pytest.raises(OperationError, match="matches 2 sessions"):
        store.resolve(settings, "")
    with pytest.raises(OperationError, match="No session matches"):
        store.resolve(settings, "claude-code:2222")


def test_short_ids_stay_unique_for_time_ordered_ids(tmp_path: Path) -> None:
    # A second Codex session from the same moment shares the first 12 characters.
    twin = "22222222-bbbb-4ccc-8ccc-333333333333"
    write_codex_session(tmp_path / "codex", session_id=twin)
    out = _ls(LsInput(agent="codex"), _noop)
    shorts = {r.session_id: r.short_id for r in out.runs}
    assert shorts == {CODEX_SESSION: "22222222-bbbb-4b", twin: "22222222-bbbb-4c"}
    claude = _ls(LsInput(agent="claude-code"), _noop).runs[0]
    assert claude.short_id == CLAUDE_SESSION[:8]
    settings = store.Settings.from_env()
    for sid, short in shorts.items():
        assert short is not None
        assert store.resolve(settings, short).session_id == sid


def test_subagent_threads_are_separate_runs_linked_to_parent(tmp_path: Path) -> None:
    child = "33333333-cccc-4ccc-8ccc-333333333333"
    write_codex_session(tmp_path / "codex", session_id=child, parent=CODEX_SESSION)
    runs = {r.session_id: r for r in _ls(LsInput(agent="codex"), _noop).runs}
    assert set(runs) == {CODEX_SESSION, child}
    assert (runs[child].parent_session_id, runs[child].thread_source) == (CODEX_SESSION, "subagent")
    parent = runs[CODEX_SESSION]
    assert (parent.parent_session_id, parent.thread_source) == (None, None)
    assert runs[child].title == parent.title == "Feature work"


def test_show_filters() -> None:
    full = _show(ShowInput(run="1111"), _noop)
    assert len(full.steps) == 11
    edits = _show(ShowInput(run="1111", edits_only=True), _noop)
    assert [s.index for s in edits.steps] == [3, 4, 5]  # Edit, Bash (opaque), Write
    assert edits.counts.steps == 11  # counts describe the whole run
    by_path = _show(ShowInput(run="2222", filter="b.py"), _noop)
    assert [s.index for s in by_path.steps] == [5]


def test_step_detail_and_bounds() -> None:
    detail = _step(StepInput(run="2222", index=6), _noop)
    assert detail.result == "2 passed"
    with pytest.raises(OperationError, match="has 13 steps"):
        _step(StepInput(run="2222", index=13), _noop)


def test_cache_is_reused_until_the_log_changes(
    sessions: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Path] = []
    adapter = store.ADAPTERS["claude-code"]
    real_parse = adapter.parse

    def counting_parse(path: Path) -> Run:
        calls.append(path)
        return real_parse(path)

    monkeypatch.setattr(adapter, "parse", counting_parse)

    _show(ShowInput(run="1111"), _noop)
    _show(ShowInput(run="1111"), _noop)
    assert len(calls) == 1

    log = sessions["claude"]
    with log.open("a") as f:
        f.write(
            json.dumps({"type": "last-prompt", "lastPrompt": "x", "sessionId": CLAUDE_SESSION})
            + "\n"
        )
    stat = log.stat()
    os.utime(log, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    _show(ShowInput(run="1111"), _noop)
    assert len(calls) == 2


def test_cli_positional_run_and_index() -> None:
    runner = CliRunner()
    app = build_cli(default_registry())
    shown = runner.invoke(app, ["show", "1111", "--edits-only"])
    assert shown.exit_code == 0, shown.output
    text = click.unstyle(shown.output)
    assert "Parser fix" in text
    assert "parser.py" in text
    step = runner.invoke(app, ["step", "2222", "5", "--json"])
    assert step.exit_code == 0, step.output
    assert [d["op"] for d in json.loads(click.unstyle(step.output))["diffs"]] == ["add", "delete"]
    missing = runner.invoke(app, ["show", "nope"])
    assert missing.exit_code == 1
    assert "No session matches" in click.unstyle(missing.output)
