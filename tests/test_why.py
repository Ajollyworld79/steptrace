"""why over real git histories, with and without a session that explains the culprit."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from steptrace.adapters.codex import CodexAdapter
from steptrace.adapters.spec import load_spec
from steptrace.cli import build_cli
from steptrace.operations import OperationError, default_registry, no_progress
from steptrace.why import WhyInput, WhyOutput, _why
from tests.fixtures import write_codex_session
from tests.gitutil import git, make_repo


@pytest.fixture
def repo(env: Path) -> Path:
    make_repo(env / "proj", {"app.txt": "good\n", "other.txt": "0\n"})
    return env / "proj"


def commit(repo: Path, subject: str, day: int, **files: str | None) -> str:
    """Commits on December `day`; a file given as None is deleted. `app__txt` is app.txt."""
    for name, content in files.items():
        path = repo / name.replace("__", ".")
        if content is None:
            path.unlink()
        else:
            path.write_text(content, encoding="utf-8", newline="")
    date = f"2026-12-{day:02}T12:00:00Z"
    git(repo, "add", "-A", date=date)
    git(repo, "commit", "-q", "-m", subject, date=date)
    return git(repo, "rev-parse", "HEAD")


def why(repo: Path, test: str, **kwargs: object) -> WhyOutput:
    return _why(WhyInput(test=test, repo=str(repo), **kwargs), no_progress)


def test_finds_the_commit_among_many(repo: Path) -> None:
    for day in range(2, 9):
        commit(repo, f"unrelated {day}", day, other__txt=f"{day}\n")
    culprit = commit(repo, "tidy up", 9, app__txt="bad\n")
    for day in range(10, 25):
        commit(repo, f"unrelated {day}", day, other__txt=f"{day}\n")

    out = why(repo, "grep -q good app.txt")

    assert out.result == "found"
    assert out.culprit is not None
    assert out.last_good is not None
    assert (out.culprit.hash, out.last_good.subject) == (culprit, "unrelated 8")
    assert out.files == ["app.txt"]
    assert "-good" in out.diff
    assert "+bad" in out.diff
    assert out.session is None
    assert len(out.probes) < 12  # not one per commit
    assert out.report.startswith(f"# Broken by commit {culprit[:8]} (2026-12-09): tidy up\n")
    assert "find the cause in the current files" in out.report


def test_finds_a_change_that_is_not_committed_and_leaves_the_repository_alone(repo: Path) -> None:
    (repo / "app.txt").write_text("bad\n")
    (repo / "new.txt").write_text("new\n")
    before = git(repo, "status", "--porcelain"), (repo / ".git" / "index").read_bytes()

    out = why(repo, "grep -q good app.txt")

    assert (out.result, out.uncommitted, out.culprit) == ("found", True, None)
    assert out.files == ["app.txt", "new.txt"]
    assert "+bad" in out.diff
    after = git(repo, "status", "--porcelain"), (repo / ".git" / "index").read_bytes()
    assert after == before


def test_an_uncommitted_fix_counts(repo: Path) -> None:
    commit(repo, "break", 2, app__txt="bad\n")
    (repo / "app.txt").write_text("good\n")
    out = why(repo, "grep -q good app.txt")
    assert out.result == "passes_now"
    assert any("does not track" in w for w in out.warnings)


def test_edits_between_two_runs_are_not_answered_from_the_cache(repo: Path) -> None:
    (repo / "app.txt").write_text("bad\n")
    assert why(repo, "grep -q good app.txt").result == "found"
    (repo / "app.txt").write_text("good and more\n")
    assert why(repo, "grep -q good app.txt").result == "passes_now"


def test_names_the_step_when_a_session_made_the_commit(env: Path) -> None:
    repo = env / "proj"
    base = make_repo(repo)
    write_codex_session(env / "codex", cwd=str(repo), commit=base)
    # The session's work is committed the next day, and the project goes on.
    culprit = commit(repo, "add a feature", 2, a__py="y\n", b__py="1\n2\n3\n", c__py=None)
    commit(repo, "later", 3, d__py="more\n")

    out = why(repo, "test -f c.py")

    assert out.culprit is not None
    assert out.culprit.hash == culprit
    assert out.session is not None
    assert (out.session.run_id.partition(":")[0], out.session.first_bad_step) == ("codex", 5)
    assert out.session_title == "Feature work"
    assert out.report.startswith("# Broken by step #5 of a codex session, in commit ")
    assert "delete `c.py`" in out.report
    assert out.report.count("\n# ") == 0


def test_names_the_step_when_nothing_is_committed_yet(env: Path) -> None:
    repo = env / "proj"
    write_codex_session(env / "codex", cwd=str(repo), commit=make_repo(repo))
    (repo / "c.py").unlink()  # as the session left it, however long ago that is

    out = why(repo, "test -f c.py")

    assert out.uncommitted
    assert out.session is not None
    assert out.session.first_bad_step == 5


def test_a_new_test_is_also_used_inside_the_session(env: Path) -> None:
    repo = env / "proj"
    write_codex_session(env / "codex", cwd=str(repo), commit=make_repo(repo))
    (repo / "c.py").unlink()
    (repo / "check.sh").write_text("test -f c.py\n", newline="")

    out = why(repo, "sh check.sh")

    assert out.session is not None
    assert out.session.first_bad_step == 5


def test_names_the_step_of_a_moved_repository(env: Path) -> None:
    repo = env / "proj"
    base = make_repo(repo)
    write_codex_session(env / "codex", cwd=str(repo), commit=base)
    commit(repo, "add a feature", 2, c__py=None)
    (env / "new-home").mkdir()
    moved = repo.rename(env / "new-home" / "proj")

    out = why(moved, "test -f c.py")

    assert out.session is not None
    assert out.session.first_bad_step == 5


def test_a_session_that_does_not_show_the_break_is_not_blamed(env: Path) -> None:
    repo = env / "proj"
    base = make_repo(repo)
    write_codex_session(env / "codex", cwd=str(repo), commit=base)
    # Someone else broke a.py after the session, which had changed it to "y".
    commit(repo, "session's work", 2, a__py="y\n")
    commit(repo, "by hand", 3, a__py="broken\n")

    out = why(repo, "! grep -q broken a.py")

    assert out.culprit is not None
    assert out.culprit.subject == "by hand"
    assert out.session is None
    assert any("none could be confirmed" in w for w in out.warnings)


def test_a_new_test_nobody_committed_is_tried_on_old_code(repo: Path) -> None:
    culprit = commit(repo, "break", 5, app__txt="bad\n")
    commit(repo, "later", 6, other__txt="1\n")
    (repo / "check.sh").write_text("grep -q good app.txt\n", newline="")

    out = why(repo, "sh check.sh")

    assert out.culprit is not None
    assert out.culprit.hash == culprit


def test_a_committed_test_younger_than_the_bug_is_tried_on_old_code(repo: Path) -> None:
    culprit = commit(repo, "break", 5, app__txt="bad\n")
    commit(repo, "add a test that shows it", 6, check__sh="grep -q good app.txt\n")
    commit(repo, "later", 7, other__txt="1\n")

    out = why(repo, "sh check.sh")

    assert out.culprit is not None
    assert out.culprit.hash == culprit
    assert any("today's check.sh" in w for w in out.warnings)


def test_the_arrival_of_a_file_the_command_names_can_be_the_culprit(repo: Path) -> None:
    commit(repo, "unrelated", 2, other__txt="1\n")
    culprit = commit(repo, "add a stray file", 3, stray__txt="x\n")
    commit(repo, "later", 4, other__txt="2\n")
    out = why(repo, "! test -f stray.txt")
    assert out.culprit is not None
    assert out.culprit.hash == culprit


def test_the_culprit_can_be_on_a_merged_branch(repo: Path) -> None:
    git(repo, "checkout", "-q", "-b", "feature")
    commit(repo, "feature 1", 2, feature__txt="1\n")
    culprit = commit(repo, "feature 2", 3, app__txt="bad\n")
    commit(repo, "feature 3", 4, feature__txt="3\n")
    git(repo, "checkout", "-q", "main")
    commit(repo, "on main", 5, other__txt="1\n")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge", "feature", date="2026-12-06T12:00:00Z")

    out = why(repo, "grep -q good app.txt")

    assert out.culprit is not None
    assert out.culprit.hash == culprit


def test_the_very_first_commit_and_a_test_that_never_passed(repo: Path) -> None:
    out = why(repo, "false")
    assert out.result == "never_passed"
    commit(repo, "more", 2, other__txt="1\n")
    out = why(repo, "false")
    assert (out.result, len(out.probes)) == ("never_passed", 2)
    assert any("can pass at all" in w for w in out.warnings)


def test_commits_that_cannot_be_tested_leave_a_range(repo: Path) -> None:
    commit(repo, "maybe", 2, app__txt="untestable\n")
    commit(repo, "surely", 3, app__txt="bad\n")
    out = why(repo, "grep -q untestable app.txt && exit 125; grep -q good app.txt")
    assert out.result == "inconclusive"
    assert {c.subject for c in out.candidates} == {"maybe", "surely"}


def test_old_code_that_lacks_a_tool_is_skipped_not_blamed(repo: Path) -> None:
    commit(repo, "old setup", 2, tool__txt="old\n")
    commit(repo, "new setup", 3, tool__txt=None)
    commit(repo, "break", 4, app__txt="bad\n")
    out = why(repo, "test ! -f tool.txt || no-such-tool-here; [ $? = 0 ] && grep -q good app.txt")
    assert out.culprit is not None
    assert out.culprit.subject == "break"


def test_runs_in_the_given_subfolder(env: Path) -> None:
    repo = env / "proj"
    make_repo(repo, {"backend/app.txt": "good\n"})
    (repo / "backend" / "app.txt").write_text("bad\n")
    out = why(repo / "backend", "grep -q good app.txt")
    assert out.uncommitted


def test_a_failing_setup_is_said_and_not_blamed(repo: Path) -> None:
    out = why(repo, "true", setup="echo no network; exit 3")
    assert out.result == "inconclusive"
    assert any("no network" in w for w in out.warnings)


def test_outside_a_repository_and_without_commits(env: Path) -> None:
    (env / "plain").mkdir()
    with pytest.raises(OperationError, match="not in a git repository"):
        why(env / "plain", "true")
    git(env / "plain", "init", "-q")
    with pytest.raises(OperationError, match="git could not read"):
        why(env / "plain", "true")


def test_a_large_change_is_cut_and_says_where_the_rest_is(repo: Path) -> None:
    big = "".join(f"line {i}\n" for i in range(3000))
    (repo / "app.txt").write_text("bad\n" + big)
    report = why(repo, "grep -q good app.txt").report
    assert "[… the rest: git diff HEAD]" in report
    assert len(report) < 8000

    git(repo, "checkout", "-q", "app.txt")
    culprit = commit(repo, "big", 2, app__txt="bad\n" + big)
    assert f"[… the rest: git show {culprit[:8]}]" in why(repo, "grep -q good app.txt").report


def test_progress_does_not_bury_the_report_in_a_pipe(repo: Path) -> None:
    (repo / "app.txt").write_text("bad\n")
    args = ["why", "grep -q good app.txt", "--repo", str(repo), "--markdown"]
    result = CliRunner().invoke(build_cli(default_registry()), args)
    assert result.output.startswith("# Broken by")  # stdout and stderr together


def test_cli_prints_the_report(repo: Path) -> None:
    (repo / "app.txt").write_text("bad\n")
    args = ["why", "grep -q good app.txt", "--repo", str(repo)]
    result = CliRunner().invoke(build_cli(default_registry()), [*args, "--markdown"])
    assert result.exit_code == 0
    assert result.stdout.startswith("# Broken by a change that is not committed yet\n")
    assert CliRunner().invoke(build_cli(default_registry()), args).exit_code == 0


def test_starts_where_a_session_last_saw_the_test_pass(env: Path) -> None:
    repo = env / "proj"
    base = make_repo(repo, {"a.py": "x\n", "pytest.ini": ""})
    write_codex_session(env / "codex", cwd=str(repo), commit=base)  # runs `pytest` on Dec 1
    for day in range(2, 20):
        commit(repo, f"{day}", day, a__py=f"{day}\n")
    seen: list[str] = []
    _why(WhyInput(test="pytest", repo=str(repo)), lambda message, *_, **__: seen.append(message))
    tested = [m for m in seen if m.startswith("Testing")]
    assert base[:8] in tested[1]  # right after today's code


@pytest.mark.parametrize(
    ("output", "failed"),
    [
        (
            "Chunk ID: 1\nWall time: 0.1 seconds\nProcess exited with code 1\nOutput:\n1 failed",
            True,
        ),
        (
            "Chunk ID: 1\nWall time: 0.1 seconds\nProcess exited with code 0\nOutput:\n2 passed",
            False,
        ),
        ("Exit code: 2\nWall time: 1 seconds\nOutput:\nboom", True),
        ('Script completed\nOutput:\n{"chunk_id":"a","wall_time_seconds":0.2,"exit_code":1}', True),
        ('{"output":"1 failed","metadata":{"exit_code":1,"duration_seconds":0.1}}', True),
        # A command that prints about exit codes did not fail itself.
        ("Process exited with code 0\nOutput:\nProcess exited with code 1\nExit code: 1", False),
        ("2 passed", False),
    ],
)
def test_codex_commands_that_failed_are_marked(output: str, failed: bool) -> None:
    assert load_spec("codex").command_failed(output) is failed


def test_a_failed_codex_command_is_an_error_but_may_still_have_changed_files(
    tmp_path: Path,
) -> None:
    log = write_codex_session(tmp_path / "codex")
    text = log.read_text(encoding="utf-8")
    log.write_text(text.replace("2 passed", "Process exited with code 1\\nOutput:\\n1 failed"))
    step = CodexAdapter().parse(log).steps[6]
    assert (step.status, step.side_effects) == ("error", "opaque")
