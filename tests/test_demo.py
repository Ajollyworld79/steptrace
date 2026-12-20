"""steptrace demo: the sample session must rebuild exactly and bisect to its planted bug."""

import shlex
import sys
from pathlib import Path

import pytest

from steptrace.bisect import BisectInput, _bisect
from steptrace.demo import DemoInput, _demo
from steptrace.operations import OperationError
from steptrace.operations import no_progress as _noop
from steptrace.reconstruct import load_reconstruction
from steptrace.store import Settings, load_run, resolve

TEST = f"{shlex.quote(Path(sys.executable).as_posix())} -B -m unittest -q"
"""Forward slashes: on Windows the command runs in Git Bash, where `\\` is an escape."""


def test_bisect_finds_the_planted_bug(env: Path) -> None:
    with pytest.raises(OperationError, match="steptrace demo"):
        resolve(Settings.from_env(), "demo")
    demo = _demo(DemoInput(), _noop)

    out = _bisect(BisectInput(run="demo", test=TEST), _noop)

    assert out.result == "found", out.model_dump_json(indent=1)[-4000:]
    assert out.first_bad_step == demo.bug_step
    assert out.warnings == []  # nothing in the demo is opaque or inexact
    assert any("drift" in note.text for note in out.context if note.kind == "user")
    settings = Settings.from_env()
    recon = load_reconstruction(load_run(settings, resolve(settings, "demo")), settings)
    assert {f.status for f in recon.steps} <= {"ok", "opaque"}
    assert all(check.ok for check in recon.checks)


def test_rebuilding_reuses_cached_results(env: Path) -> None:
    _demo(DemoInput(), _noop)
    first = _bisect(BisectInput(run="demo", test=TEST), _noop)
    _demo(DemoInput(), _noop)
    again = _bisect(BisectInput(run="demo", test=TEST), _noop)
    assert again.first_bad_step == first.first_bad_step
    assert all(p.cached for p in again.probes)


def test_never_deletes_a_directory_it_did_not_create(env: Path) -> None:
    mine = env / "home" / "demo" / "notes.txt"
    mine.parent.mkdir(parents=True)
    mine.write_text("keep me")
    with pytest.raises(OperationError, match="not created by steptrace demo"):
        _demo(DemoInput(), _noop)
    assert mine.read_text() == "keep me"
