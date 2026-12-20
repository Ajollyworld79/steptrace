"""The omp adapter: numbered diffs, the session tree, subagents and rebuilding files."""

import os
from pathlib import Path

import pytest

from steptrace.adapters.text import numbered_to_diff
from steptrace.blobs import BlobStore
from steptrace.model import Run
from steptrace.operations import no_progress
from steptrace.patching import apply, hunks_from_numbered
from steptrace.reconstruct import Reconstruction, load_reconstruction
from steptrace.run_ops import StepInput, _step
from steptrace.store import Settings, list_runs, load_run, resolve
from tests.fixtures import OMP_CONTINUED, OMP_HELPER, OMP_SESSION, write_omp_session
from tests.gitutil import git, make_repo


@pytest.mark.parametrize(
    ("before", "diff", "after"),
    [
        # Context and removed lines carry old numbers, added lines new ones.
        ("a\nb\n", " 1|a\n-2|b\n+2|c\n+3|d", "a\nc\nd\n"),
        # A later group is placed after the line count changed by an earlier one.
        (
            "a\nb\ne\nf\ng\nh\ni\nj\n",
            " 1|a\n-2|b\n+2|c\n+3|d\n\n 7|i\n+9|new",
            "a\nc\nd\ne\nf\ng\nh\ni\nnew\nj\n",
        ),
        # A pure insertion without context is placed by its new line number.
        ("a\nb\nc\n", " 1|a\n+2|n\n\n+5|z", "a\nn\nb\nc\nz\n"),
        # Context shown alone (omp prints surrounding structure) is not a change.
        ("a\nb\nc\n", " 1|a\n\n-3|c", "a\nb\n"),
    ],
)
def test_numbered_diffs_apply(before: str, diff: str, after: str) -> None:
    result = apply(before, hunks_from_numbered(diff))
    assert (result.text, result.max_offset) == (after, 0)


def test_numbered_diff_renders_as_unified() -> None:
    assert numbered_to_diff("p.py", " 1|a\n-2|b\n+2|c\n+3|d") == (
        "--- a/p.py\n+++ b/p.py\n@@ -1,2 +1,3 @@\n a\n-b\n+c\n+d\n"
    )


def omp_run(ref: str = "3333") -> Run:
    settings = Settings.from_env()
    return load_run(settings, resolve(settings, ref))


def test_parses_the_active_branch_with_subagent_changes(env: Path) -> None:
    write_omp_session(env / "omp" / "sessions")
    run = omp_run()
    assert [
        (s.index, s.kind, s.tool, s.side_effects, s.parent, s.sidechain) for s in run.steps
    ] == [
        (0, "user", None, "none", None, False),
        (1, "reasoning", None, "none", None, False),
        (2, "assistant", None, "none", None, False),
        (3, "tool", "edit", "files", None, False),
        (4, "tool", "write", "files", None, False),
        (5, "tool", "bash", "opaque", None, False),
        (6, "file_change", "bash", "files", 5, False),
        (7, "tool", "write", "none", None, False),
        (8, "tool", "edit", "none", None, False),
        (9, "tool", "task", "opaque", None, False),
        (10, "file_change", "edit", "files", 9, True),
        (11, "tool", "bash", "opaque", 9, True),
        (12, "tool", "edit", "files", None, False),
        (13, "event", None, "none", None, False),
        (14, "user", None, "none", None, False),
    ]
    parser, new = (os.path.normpath(f"{run.cwd}/{name}") for name in ("parser.py", "new.py"))
    assert [(e.path, e.op, e.added, e.removed) for s in run.steps for e in s.effects] == [
        (parser, "update", 2, 1),
        (new, "update", 2, 0),  # a relative write path, resolved against the cwd
        (new, "update", 1, 1),
        (parser, "update", 1, 0),
        (parser, "update", 1, 0),
    ]
    assert run.steps[10].summary == "Helper: parser.py"
    assert (run.version, run.diagnostics.version_tested) == ("19.7.1", True)
    assert run.diagnostics.abandoned_entries == 2
    assert run.diagnostics.unknown_entry_types == {}
    assert any("abandoned branches" in w for w in run.diagnostics.warnings)


def test_lists_subagents_and_continuations(env: Path) -> None:
    write_omp_session(env / "omp" / "sessions")
    runs = {r.session_id: r for r in list_runs(Settings.from_env(), "omp")}
    # The continuation's copy of the Helper log is the same session, listed once.
    assert sorted(runs) == sorted([OMP_SESSION, OMP_CONTINUED, OMP_HELPER])
    helper = runs[OMP_HELPER]
    assert (helper.parent_session_id, helper.thread_source, helper.title) == (
        OMP_SESSION,
        "Helper",
        "Parser work",
    )
    continued = runs[OMP_CONTINUED]
    assert (continued.parent_session_id, continued.thread_source) == (None, None)


def test_step_detail_reads_subagent_logs(env: Path) -> None:
    write_omp_session(env / "omp" / "sessions")
    detail = _step(StepInput(run="3333", index=10), no_progress)
    assert detail.input == {"input": "[parser.py#4]"}
    assert [d.diff for d in detail.diffs] == [
        "--- a/parser.py\n+++ b/parser.py\n@@ -3,1 +3,2 @@\n d\n+e\n"
    ]


def test_rebuilds_files_including_subagent_edits(env: Path) -> None:
    repo = env / "proj"
    make_repo(repo, {"parser.py": "a\nb\n"})
    write_omp_session(env / "omp" / "sessions", cwd=str(repo))
    settings = Settings.from_env()
    run = load_run(settings, resolve(settings, "3333"))
    recon = load_reconstruction(run, settings, None)

    assert all(c.ok for c in recon.checks)
    # The first edit's snapshots are checked before and after the patch.
    assert [(c.step, c.kind) for c in recon.checks if c.step == 3] == [
        (3, "before"),
        (3, "patch"),
        (3, "after"),
    ]
    store = BlobStore(env / "home" / "blobs")
    latest = {v.path: v for v in recon.versions}
    assert {p: store.get(v.blob) if v.blob else None for p, v in latest.items()} == {
        "parser.py": "a\ninserted\nc\nd\ne\n",
        "new.py": "x\nz\n",
    }
    assert {s.index: s.status for s in recon.steps} == {
        3: "ok",
        4: "ok",
        5: "opaque",
        6: "ok",
        9: "opaque",
        10: "ok",
        11: "opaque",
        12: "ok",
    }


def rebuild_with(
    env: Path, *, helper_in_ledger: bool = True, commit: bool = False
) -> tuple[Run, Reconstruction, dict[str, str | None]]:
    """The fixture session with a change ledger, rebuilt; returns the final files too."""
    repo = env / "proj"
    make_repo(repo, {"parser.py": "a\nb\n"})
    sha = None
    if commit:
        # The agent committed parser.py after Helper's ruff had dropped "d".
        git(repo, "checkout", "-q", "-b", "agent")
        (repo / "parser.py").write_text("a\nc\ne\n", newline="")
        git(repo, "commit", "-q", "-am", "agent work", date="2026-12-01T10:00:18Z")
        sha = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
    write_omp_session(
        env / "omp" / "sessions",
        cwd=str(repo),
        ledger=True,
        helper_in_ledger=helper_in_ledger,
        commit=sha,
    )
    settings = Settings.from_env()
    run = load_run(settings, resolve(settings, "3333"))
    recon = load_reconstruction(run, settings, None)
    blobs = BlobStore(env / "home" / "blobs")
    latest = {v.path: v for v in recon.versions}
    return run, recon, {p: blobs.get(v.blob) if v.blob else None for p, v in latest.items()}


def test_ledger_makes_shell_changes_rebuildable(env: Path) -> None:
    run, recon, files = rebuild_with(env)
    # The bash call's changes come from the ledger: new.py, and notes.txt the log never saw.
    bash = next(s for s in run.steps if s.call_id == "b1" and s.kind == "tool")
    assert [
        (s.kind, [os.path.basename(e.path) for e in s.effects])
        for s in run.steps
        if s.parent == bash.index
    ] == [
        ("file_change", ["new.py"]),
        ("file_change", ["notes.txt"]),
    ]
    assert files == {"parser.py": "a\ninserted\nc\ne\n", "new.py": "x\nz\n", "notes.txt": "hello\n"}
    assert all(c.ok for c in recon.checks)
    fingerprinted = [(c.kind, c.path) for c in recon.checks if c.detail == "fingerprint"]
    assert ("before", "parser.py") in fingerprinted
    assert ("after", "notes.txt") in fingerprinted


def test_ledger_fingerprint_catches_an_unlogged_change(env: Path) -> None:
    run, recon, files = rebuild_with(env, helper_in_ledger=False)
    failed = [c for c in recon.checks if not c.ok]
    last_edit = next(s.index for s in run.steps if s.call_id == "e3")
    helper_bash = next(s.index for s in run.steps if s.call_id == "hb1")
    assert [(c.step, c.kind, c.path) for c in failed] == [(last_edit, "before", "parser.py")]
    assert f"#{helper_bash}" in failed[0].detail
    # The rebuild does not guess: the file is unknown from there on.
    assert files["parser.py"] is None


def test_agent_commit_corrects_the_rebuild(env: Path) -> None:
    # The ledger misses Helper's change, but the agent's commit shows the real file.
    _, recon, files = rebuild_with(env, helper_in_ledger=False, commit=True)
    assert [(c.kind, c.path, c.ok) for c in recon.checks if not c.ok] == [
        ("backup", "parser.py", False)
    ]
    assert "commit" in next(c.detail for c in recon.checks if c.kind == "backup")
    # The last edit then builds on the committed file, and is exact again.
    assert files["parser.py"] == "a\ninserted\nc\ne\n"
