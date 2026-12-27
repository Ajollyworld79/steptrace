"""bisect over real git repositories and the fixture sessions.

Codex fixture states (base: a.py=x, c.py, d.py):
  state 0 base · 1 after #3 (a.py=y) · 2 after #5 (+b.py, -c.py) · 3 after #9 (d.py -> e.py)
Steps #4 (exec) and #6, #8 are opaque.
"""

import json
import os
import shlex
import sys
import time
from pathlib import Path

import click
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from steptrace import demo
from steptrace.api import create_app
from steptrace.auth import AuthStore
from steptrace.bisect import (
    BisectInput,
    BisectOutput,
    Workdir,
    _bisect,
    build_states,
    editable_sources,
    failing_tests,
    missing_dependency,
    verdict_of,
)
from steptrace.blobs import BlobStore
from steptrace.cli import build_cli
from steptrace.gitrepo import Repo
from steptrace.operations import Progress, default_registry
from steptrace.operations import no_progress as _noop
from steptrace.reconstruct import FileVersion, Reconstruction
from tests.fixtures import write_claude_session, write_codex_session
from tests.gitutil import make_repo


@pytest.fixture
def codex(env: Path) -> Path:
    repo = env / "proj"
    commit = make_repo(repo)
    write_codex_session(env / "codex", cwd=str(repo), commit=commit)
    return repo


def bisect(test: str, **kwargs: object) -> BisectOutput:
    return _bisect(BisectInput(run="2222", test=test, **kwargs), _noop)


def verdicts(out: BisectOutput) -> dict[int | None, str]:
    return {p.step: p.verdict for p in out.probes}


def test_finds_first_bad_step_with_context(codex: Path) -> None:
    out = bisect("test -f c.py")

    assert (out.result, out.first_bad_step, out.last_good_step) == ("found", 5, 3)
    assert verdicts(out) == {None: "pass", 3: "pass", 5: "fail", 9: "fail"}
    assert out.culprit is not None
    assert [(d.op, d.path.split("/")[-1]) for d in out.culprit.diffs] == [
        ("add", "b.py"),
        ("delete", "c.py"),
    ]
    assert [(n.index, n.kind) for n in out.context] == [
        (0, "user"),
        (1, "reasoning"),
        (4, "tool exec"),
    ]
    # The exec call in between applies a patch from code, so it may have written files.
    assert any("#4" in w for w in out.warnings)


def test_report_tells_the_whole_story_as_markdown(codex: Path) -> None:
    out = bisect("test -f c.py || { echo 'FAILED t.py::a'; echo '```'; false; }")
    report = out.report
    assert report.startswith("# Step #5 broke the test\n")
    assert "passes after #3 and fails after step #5 of a codex session" in report
    assert "- `t.py::a`" in report
    # A fence in the output must not end the block it is quoted in.
    assert "````text\nFAILED t.py::a\n```\n````" in report
    assert "delete `c.py`" in report  # relative to the repository
    assert "**#0 user**\n\n> " in report
    assert "## Reasons for doubt" in report
    assert "find the cause in the current files" in report


@pytest.mark.skipif(sys.platform == "win32", reason="Git Bash prints /c/… paths")
@pytest.mark.parametrize("pwd", ["pwd -L", "pwd -P"])
def test_report_does_not_send_an_agent_to_the_clone(codex: Path, pwd: str) -> None:
    out = bisect(f'test -f c.py || {{ echo "`{pwd}`/c.py:1: gone"; false; }}')
    assert "text\nc.py:1: gone\n" in out.report


def test_report_without_a_culprit_is_only_the_answer(codex: Path) -> None:
    report = bisect("true").report
    assert "The test passes at the end of the session" in report
    assert "What now" not in report


def test_markdown_option_prints_the_report_unwrapped(codex: Path) -> None:
    result = CliRunner().invoke(
        build_cli(default_registry()), ["bisect", "2222", "--test", "test -f c.py", "--markdown"]
    )
    assert result.exit_code == 0
    assert result.stdout == bisect("test -f c.py").report


def test_unknown_content_keeps_the_last_known_version(env: Path) -> None:
    repo = env / "proj"
    base = make_repo(repo)
    blobs = BlobStore(env / "blobs")
    recon = Reconstruction(
        run_id="r", repo=str(repo), located_by="session cwd", base_commit=base, base_note="",
        versions=[
            FileVersion(step=3, path="a.py", blob=blobs.put("agent's work\n")),
            FileVersion(step=5, path="a.py", blob=None, known=False),
        ],
        checks=[], steps=[], outside_repo=[],
    )  # fmt: skip
    states = build_states(recon)
    workdir = Workdir(env / "work", Repo(repo), recon, blobs)
    workdir.switch(states[2])
    # The base commit's "x" would undo the agent's step #3 and invent a state.
    assert (env / "work" / "a.py").read_text() == "agent's work\n"
    assert states[2].inexact == {"a.py"}
    assert states[1].signature() != states[2].signature()


@pytest.mark.parametrize(
    ("output", "names"),
    [
        (
            "FAILED tests/t.py::test_a - TypeError: x\nERROR tests/u.py\n",
            {"tests/t.py::test_a", "tests/u.py"},
        ),
        ("ok 1 - fine\nnot ok 2 - parses dates\n", {"parses dates"}),
        (
            " FAIL  src/a.test.ts > adds\n \u00d7 src/b.test.ts > subtracts\n",
            {"src/a.test.ts > adds", "src/b.test.ts > subtracts"},
        ),
        ("3 passed in 0.1s\n", set()),
        ("FAIL: test_a (test_calc.T.test_a)\n", {"test_a (test_calc.T.test_a)"}),
        ("FAILED (failures=1)\n", set()),
        # The time differs between runs of the same test; the heading is not a test.
        ("\u2716 add (1.25ms)\n\u2716 failing tests:\n", {"add"}),
        ("--- FAIL: TestAdd (0.0s)\n    --- FAIL: TestAdd/n (0.0s)\n", {"TestAdd", "TestAdd/n"}),
        ("test tests::adds ... FAILED\ntest tests::ok ... ok\n", {"tests::adds"}),
        (
            "[ERROR] Failures: \n[ERROR]   CalcTest.add:12 expected: <5> but was: <-1>\n",
            {"CalcTest.add"},
        ),
        ("CalcTest > add() FAILED\n", {"CalcTest > add()"}),
        ("  Failed Shop.CalcTests.Add [12 ms]\n", {"Shop.CalcTests.Add"}),
        ("rspec ./spec/calc_spec.rb:4 # Calc adds\n", {"Calc adds"}),
        ("1) CalcTest::testAdd\n", {"CalcTest::testAdd"}),
        ("Test Case '-[Calc testAdd]' failed (0.1 seconds)\n", {"-[Calc testAdd]"}),
    ],
)  # fmt: skip
def test_failing_tests_from_common_runners(output: str, names: set[str]) -> None:
    assert failing_tests(output) == names


@pytest.mark.build_cache
def test_an_edit_of_the_same_size_is_not_hidden_by_a_build_cache(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Python reuses bytecode when the source has the same size and whole-second time."""
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    monkeypatch.delenv("PYTHONPYCACHEPREFIX", raising=False)
    base = {"calc.py": "# v0\ndef add(a, b):\n    return a + b\n"}
    monkeypatch.setattr(demo, "BASE_FILES", base)

    def story(r: demo._Recorder) -> None:
        r.user("Improve it")
        r.edit("calc.py", "v0", "v1")
        r.edit("calc.py", "a + b", "a - b")
        r.bug_step = r.steps - 1
        r.edit("calc.py", "v1", "v2")

    monkeypatch.setattr(demo, "_story", story)
    recorded = demo._demo(demo.DemoInput(), _noop)
    python = shlex.quote(Path(sys.executable).as_posix())

    out = _bisect(
        BisectInput(
            run="demo", test=f"{python} -c 'import calc; assert calc.add(2, 3) == 5'", linear=True
        ),
        _noop,
    )

    assert [p.verdict for p in out.probes] == ["pass", "pass", "fail", "fail"]
    assert out.first_bad_step == recorded.bug_step


def test_a_clock_set_back_does_not_reuse_a_timestamp(env: Path) -> None:
    repo = env / "proj"
    base = make_repo(repo)
    blobs = BlobStore(env / "blobs")
    recon = Reconstruction(
        run_id="r", repo=str(repo), located_by="session cwd", base_commit=base, base_note="",
        versions=[FileVersion(step=3, path="a.py", blob=blobs.put("y\n"))],
        checks=[], steps=[], outside_repo=[],
    )  # fmt: skip
    workdir = Workdir(env / "work", Repo(repo), recon, blobs)
    # The last test ran at a time the clock, since set back, has not reached again.
    workdir.used_at = time.time() + 5
    workdir.switch(build_states(recon)[1])
    assert int((env / "work" / "a.py").stat().st_mtime) > int(workdir.used_at)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX virtualenv layout and quoting")
def test_editable_installs_are_imported_from_the_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, clone = tmp_path / "repo", tmp_path / "clone"
    (repo / "src").mkdir(parents=True)
    site = repo / ".venv" / "lib" / "python3.14" / "site-packages"
    site.mkdir(parents=True)
    (repo / ".venv" / "pyvenv.cfg").write_text("")
    (site / "_editable_impl_x.pth").write_text(f"{repo / 'src'}\n")
    (site / "other.pth").write_text(f"import something\n{tmp_path / 'elsewhere'}\n")

    assert editable_sources(f"{repo}/.venv/bin/python -m pytest", repo, clone) == [clone / "src"]
    assert editable_sources("python3 -m pytest", repo, clone) == []

    # The same virtualenv, activated instead of named by its path.
    program = repo / ".venv" / "bin" / "pytest"
    program.parent.mkdir()
    program.write_text("#!/bin/sh\n")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", str(program.parent), prepend=os.pathsep)
    assert editable_sources("pytest -x", repo, clone) == [clone / "src"]


def test_a_missing_dependency_is_named_with_the_install_command(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / "package-lock.json").write_text("{}")
    advice = missing_dependency("> test\n> tsc\n\nsh: tsc: command not found\n", tmp_path)
    assert advice is not None
    assert "tsc: command not found" in advice
    assert "--setup 'npm ci'" in advice
    # The project's own missing file is a real failure, not a missing dependency.
    assert missing_dependency("Error: Cannot find module './calc'\n", tmp_path) is None
    assert missing_dependency("AssertionError: 4 != 5\n", tmp_path) is None


def test_failing_at_start_explains_a_missing_tool(codex: Path) -> None:
    out = bisect("no-such-tool-here")
    assert out.result == "fails_at_start"
    assert any("--setup" in w for w in out.warnings)


@pytest.mark.parametrize("linear", [False, True])
def test_finds_the_break_of_a_test_the_session_added(codex: Path, linear: bool) -> None:
    # Like a test of new code: fails at the base, passes from #3, breaks at #9.
    out = bisect("grep -q y a.py && test ! -f e.py", linear=linear)
    assert (out.result, out.first_bad_step, out.last_good_step) == ("found", 9, 5)
    assert any("also fails at the base commit" in w for w in out.warnings)


def test_a_test_that_never_passes_points_to_linear(codex: Path) -> None:
    out = bisect("false")
    assert out.result == "fails_at_start"
    assert any("--linear" in w for w in out.warnings)


def test_linear_blames_the_break_that_was_never_fixed(codex: Path) -> None:
    # Breaks at #3, is fixed at #5, breaks again differently at #9 and stays broken.
    test = (
        'if test -f e.py; then echo "FAILED t.py::moved"; exit 1; fi;'
        ' if test -f c.py && ! grep -q x a.py; then echo "FAILED t.py::a"; exit 1; fi'
    )
    out = bisect(test, linear=True)
    assert [(t.kind, t.at_step) for t in out.transitions] == [
        ("broke", 3),
        ("fixed", 5),
        ("broke", 9),
    ]
    assert (out.first_bad_step, out.last_good_step) == (9, 5)
    # Plain bisect lands on the earlier break and says its failure is not the final one.
    plain = bisect(test)
    assert plain.first_bad_step == 3
    assert any(
        "fails differently at #3 (t.py::a) than at the end (t.py::moved)" in w
        for w in plain.warnings
    )


def test_read_only_steps_in_between_are_not_blamed(env: Path) -> None:
    repo = env / "proj"
    make_repo(repo)
    write_claude_session(env / "claude" / "projects", cwd=str(repo))
    # The Bash step #4 (`pytest -q`) only reads, so the Write at #5 is blamed alone.
    out = _bisect(BisectInput(run="1111", test="test ! -f new.py"), _noop)
    assert (out.first_bad_step, out.last_good_step) == (5, 3)
    assert out.warnings == []


def test_results_are_cached_per_state(codex: Path, tmp_path: Path) -> None:
    log = tmp_path / "runs.log"
    command = f"echo run >> {shlex.quote(log.as_posix())}; test -f c.py"
    first = bisect(command)
    runs = len(log.read_text().splitlines())
    assert runs == len(first.probes) == 4

    again = bisect(command)
    assert all(p.cached for p in again.probes)
    assert len(log.read_text().splitlines()) == runs  # nothing re-ran
    assert again.first_bad_step == 5


@pytest.mark.parametrize(("test", "result"), [("false", "fails_at_start"), ("true", "no_failure")])
def test_endpoints_decide_whether_there_is_anything_to_find(
    codex: Path, test: str, result: str
) -> None:
    out = bisect(test)
    assert out.result == result
    assert out.first_bad_step is None


@pytest.mark.parametrize("skip", ["exit 125", "sleep 5"])
def test_skipped_states_leave_candidates(codex: Path, skip: str) -> None:
    # Only state 2 (b.py added, d.py not yet moved) is untestable.
    out = bisect(f"if test -f b.py && test -f d.py; then {skip}; fi; test -f c.py", timeout=1)

    assert out.result == "inconclusive"
    assert out.candidates == [5, 9]
    assert verdicts(out)[5] == "skip"


def test_linear_reports_every_change(codex: Path) -> None:
    command = "test -f e.py || grep -q '^x$' a.py"  # breaks at #3, fixed at #9

    assert bisect(command).result == "no_failure"  # the end passes, so a plain bisect stops

    out = bisect(command, linear=True)
    assert [(t.kind, t.after_step, t.at_step) for t in out.transitions] == [
        ("broke", None, 3),
        ("fixed", 5, 9),
    ]
    assert (out.result, out.first_bad_step, out.last_good_step) == ("found", 3, None)


def test_setup_runs_per_state_and_its_failure_skips(codex: Path) -> None:
    ok = bisect("test -f .ready && test -f c.py", setup="touch .ready")
    assert ok.first_bad_step == 5

    broken = bisect("test -f c.py", setup="echo no network; exit 3")
    assert broken.warnings == ["The --setup command failed (setup exited 3) / no network"]
    assert broken.result == "inconclusive"
    assert "setup exited 3" in broken.probes[0].output


def test_changes_a_test_makes_to_other_tracked_files_are_reset(codex: Path) -> None:
    # The test fails if an earlier run's edit to parser.py (untouched by the session) leaked.
    out = bisect("! grep -q junk parser.py && echo junk >> parser.py && test -f c.py")
    assert (out.result, out.first_bad_step) == ("found", 5)


def test_claude_session(env: Path) -> None:
    repo = env / "proj"
    make_repo(repo)
    write_claude_session(env / "claude" / "projects", cwd=str(repo))

    out = _bisect(BisectInput(run="1111", test="! grep -q '^c$' parser.py"), _noop)

    assert (out.result, out.first_bad_step, out.last_good_step) == ("found", 3, None)
    notes = {n.kind: n.text for n in out.context}
    assert notes == {
        "user": "Fix the parser",
        "reasoning": "Look at parser.py",
        "assistant": "I'll edit it.",
    }


@pytest.mark.parametrize(
    ("outcomes", "verdict", "flaky"),
    [
        (["pass", "fail", "fail"], "fail", True),
        (["pass", "skip"], "pass", False),
        (["pass", "fail"], "skip", True),
        (["skip", "skip"], "skip", False),
    ],
)
def test_majority_verdict(outcomes: list[str], verdict: str, flaky: bool) -> None:
    assert verdict_of(outcomes) == (verdict, flaky)  # type: ignore[arg-type]


def test_progress_reports_each_tested_step(codex: Path) -> None:
    events: list[dict[str, object]] = []

    def record(
        message: str, fraction: float | None = None, data: dict[str, object] | None = None
    ) -> None:
        if data and data.get("phase") == "tested":
            events.append(data)

    progress: Progress = record
    _bisect(BisectInput(run="2222", test="test -f c.py"), progress)
    assert [(e["step"], e["verdict"]) for e in events] == [
        (None, "pass"),
        (9, "fail"),
        (3, "pass"),
        (5, "fail"),
    ]


def test_cli(codex: Path) -> None:
    result = CliRunner().invoke(
        build_cli(default_registry()), ["bisect", "2222", "--test", "test -f c.py"]
    )
    assert result.exit_code == 0, result.output
    assert "First bad step: #5 (last good: #3)" in click.unstyle(result.output)


def test_api_job_streams_progress_then_result(codex: Path) -> None:
    host = "127.0.0.1:9000"
    app = create_app(
        default_registry(),
        auth=AuthStore.in_memory("t"),
        allowed_hosts={host},
        allowed_origins=set(),
        static_dir=None,
    )
    client = TestClient(app, base_url=f"http://{host}")
    auth = {"Authorization": "Bearer t"}

    assert client.post("/api/jobs/nope", json={}, headers=auth).status_code == 404
    assert client.post("/api/jobs/bisect", json={"run": "2222"}, headers=auth).status_code == 422

    job = client.post(
        "/api/jobs/bisect", json={"run": "2222", "test": "test -f c.py"}, headers=auth
    )
    job_id = job.json()["id"]
    with client.stream("GET", f"/api/jobs/{job_id}/events", headers=auth) as resp:
        body = "".join(resp.iter_text())

    events = [
        (
            block.split("\n")[0].removeprefix("event: "),
            json.loads(block.split("\n")[1].removeprefix("data: ")),
        )
        for block in body.strip().split("\n\n")
        if block.startswith("event:")
    ]
    kinds = [k for k, _ in events]
    assert kinds[-1] == "result", events[-1]
    assert kinds.count("result") == 1
    assert "progress" in kinds
    assert events[-1][1]["first_bad_step"] == 5
    assert client.get("/api/jobs/missing/events", headers=auth).status_code == 404
