"""The Pi adapter: Pi's display diffs, its edit and write tools, and rebuilding files.

The edit results below are what Pi's own edit code logs (`generateEditDiff` in Pi 1.10's
`packages/coding-agent/src/core/tools/edit-diff.ts`, run on these inputs).
"""

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest

from steptrace import store
from steptrace.adapters.pi import PiAdapter
from steptrace.blobs import BlobStore
from steptrace.patching import apply, hunks_from_numbered
from steptrace.reconstruct import load_reconstruction
from steptrace.store import Settings, list_runs, load_run, resolve
from tests.gitutil import make_repo

SESSION = "66666666-ffff-4fff-8fff-666666666666"
LONG = "".join(f"line {i}\n" for i in range(1, 31))

PARSER_EDIT = {
    "diff": " 1 a\n 2 b\n+3 c",
    "patch": "--- parser.py\n+++ parser.py\n@@ -1,2 +1,3 @@\n a\n b\n+c\n",
    "firstChangedLine": 3,
}
LONG_DIFF = (
    "  1 line 1\n  2 line 2\n- 3 line 3\n+ 3 line three\n  4 line 4\n  5 line 5\n"
    "  6 line 6\n  7 line 7\n    ...\n 22 line 22\n 23 line 23\n 24 line 24\n"
    " 25 line 25\n+26 line 25b\n 26 line 26\n 27 line 27\n 28 line 28\n 29 line 29\n    ..."
)
LONG_EDIT = {"diff": LONG_DIFF, "firstChangedLine": 3}


@pytest.fixture(autouse=True)
def _registered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(store.ADAPTERS, "pi", PiAdapter())


def _entry(n: int, message: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "message",
        "id": f"e{n}",
        "parentId": f"e{n - 1}" if n > 1 else None,
        "timestamp": f"2026-12-01T10:00:{n:02d}.000Z",
        "message": message,
    }


def _call(call_id: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": [{"type": "toolCall", "id": call_id, "name": name, "arguments": args}],
        "api": "anthropic-messages",
        "provider": "anthropic",
        "model": "m",
        "stopReason": "toolUse",
        "timestamp": 0,
    }


def _result(call_id: str, name: str, details: Any, *, error: bool = False) -> dict[str, Any]:
    return {
        "role": "toolResult",
        "toolCallId": call_id,
        "toolName": name,
        "content": [{"type": "text", "text": "failed" if error else "done"}],
        "details": details,
        "isError": error,
        "timestamp": 0,
    }


def write_pi_session(root: Path, cwd: str, extra: list[dict[str, Any]] | None = None) -> Path:
    """Steps: 0 prompt · 1 edit parser.py · 2 write new.py · 3 bash (opaque) · 4 edit
    long.py in two places (older argument form) · 5 a rejected edit · 6 reply."""
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "Fix the parser"}], "timestamp": 0},
        _call(
            "c1", "edit", {"path": "parser.py", "edits": [{"oldText": "b\n", "newText": "b\nc\n"}]}
        ),
        _result("c1", "edit", PARSER_EDIT),
        _call("c2", "write", {"path": f"{cwd}/new.py", "content": "print(1)\n"}),
        _result("c2", "write", None),
        _call("c3", "bash", {"command": "pytest -q"}),
        _result("c3", "bash", None),
        _call("c4", "edit", {"path": "long.py", "oldText": "line 3\n", "newText": "line three\n"}),
        _result("c4", "edit", LONG_EDIT),
        _call("c5", "edit", {"path": "parser.py", "edits": [{"oldText": "zzz", "newText": "y"}]}),
        _result("c5", "edit", None, error=True),
        {"role": "assistant", "content": [{"type": "text", "text": "Done"}], "timestamp": 0},
    ]
    entries: list[dict[str, Any]] = [
        {
            "type": "session",
            "version": 3,
            "id": SESSION,
            "timestamp": "2026-12-01T10:00:00.000Z",
            "cwd": cwd,
        },
        *(_entry(n, m) for n, m in enumerate(messages, start=1)),
        {
            "type": "session_info",
            "id": "e99",
            "parentId": f"e{len(messages)}",
            "timestamp": "2026-12-01T10:01:00.000Z",
            "name": "Parser work",
        },
        *(extra or []),
    ]
    folder = root / ("--" + re.sub(r"[^A-Za-z0-9]+", "-", cwd).strip("-") + "--")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"2026-12-01T10-00-00-000Z_{SESSION}.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    return path


def test_display_diffs_become_hunks_that_apply() -> None:
    hunks = hunks_from_numbered(PiAdapter._numbered(LONG_DIFF))
    after = LONG.replace("line 3\n", "line three\n").replace("line 25\n", "line 25\nline 25b\n")
    assert len(hunks) == 2
    assert apply(LONG, hunks).text == after


def test_lists_and_parses_a_session(env: Path) -> None:
    write_pi_session(env / "pi" / "sessions", cwd="/tmp/demo")
    [summary] = list_runs(Settings.from_env())
    assert (summary.id, summary.agent, summary.title, summary.cwd) == (
        f"pi:{SESSION}",
        "pi",
        "Parser work",
        "/tmp/demo",
    )

    run = load_run(Settings.from_env(), summary)
    tools = [(s.tool, s.side_effects, s.status) for s in run.steps if s.kind == "tool"]
    assert tools == [
        ("edit", "files", "ok"),
        ("write", "files", "ok"),
        ("bash", "opaque", "ok"),
        ("edit", "files", "ok"),
        ("edit", "none", "error"),
    ]
    effects = [(e.path, e.added, e.removed) for s in run.steps for e in s.effects]
    assert effects == [
        (os.path.normpath("/tmp/demo/parser.py"), 1, 0),
        (os.path.normpath("/tmp/demo/new.py"), 1, 0),
        (os.path.normpath("/tmp/demo/long.py"), 2, 1),
    ]
    assert run.diagnostics.version_tested
    assert not run.diagnostics.unknown_entry_types


def test_rebuilds_the_files(env: Path) -> None:
    repo = env / "proj"
    make_repo(repo, {"parser.py": "a\nb\n", "long.py": LONG})
    write_pi_session(env / "pi" / "sessions", cwd=str(repo))
    settings = Settings.from_env()
    run = load_run(settings, resolve(settings, "666666"))
    recon = load_reconstruction(run, settings, None)

    assert recon.checks
    assert all(c.ok for c in recon.checks)
    blobs = BlobStore(env / "home" / "blobs")
    latest = {v.path: blobs.get(v.blob) if v.blob else None for v in recon.versions}
    assert latest == {
        "parser.py": "a\nb\nc\n",
        "new.py": "print(1)\n",
        "long.py": LONG.replace("line 3\n", "line three\n").replace(
            "line 25\n", "line 25\nline 25b\n"
        ),
    }
    assert {s.status for s in recon.steps if s.status != "opaque"} == {"ok"}


def test_reports_unknown_entry_types(env: Path) -> None:
    extra = [
        {"type": "brand_new", "id": "x1", "parentId": "e99", "timestamp": "2026-12-01T10:02:00Z"}
    ]
    write_pi_session(env / "pi" / "sessions", cwd="/tmp/demo", extra=extra)
    settings = Settings.from_env()
    run = load_run(settings, resolve(settings, "666666"))
    assert run.diagnostics.unknown_entry_types == {"brand_new": 1}
