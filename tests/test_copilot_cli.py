"""The Copilot CLI adapter: both log layouts, edit tools, drift and rebuilding files."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from steptrace import store
from steptrace.adapters.base import Change
from steptrace.adapters.copilot_cli import CopilotCliAdapter
from steptrace.blobs import BlobStore
from steptrace.model import Run
from steptrace.patching import Hunk, PatchChunk, Replacement
from steptrace.reconstruct import load_reconstruction
from steptrace.store import Settings, list_runs, load_run, resolve
from tests.gitutil import make_repo

SESSION = "5c0a7d3e-1111-4222-8333-444455556666"
VERSION = "1.0.100"
START = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)

PATCH = """*** Begin Patch
*** Update File: a.py
@@
-x
+y
*** Add File: docs.md
+doc
*** Delete File: c.py
*** Update File: d.py
*** Move to: e.py
*** End Patch"""

EDIT_DIFF = (
    "diff --git a/parser.py b/parser.py\n--- a/parser.py\n+++ b/parser.py\n"
    "@@ -1,2 +1,2 @@\n a\n-b\n+c\n"
)


class Log:
    """Builds the events of one session in the order the CLI writes them."""

    def __init__(self, cwd: str) -> None:
        self.cwd = cwd
        self.events: list[dict[str, Any]] = []
        self.calls = 0

    def add(self, kind: str, data: dict[str, Any], **envelope: Any) -> dict[str, Any]:
        n = len(self.events)
        event = {
            "type": kind,
            "data": data,
            "id": f"ev-{n}",
            "timestamp": f"2026-12-01T10:00:{n:02d}.000Z",
            "parentId": f"ev-{n - 1}" if n else None,
            **envelope,
        }
        self.events.append(event)
        return event

    def start(self, version: str = VERSION, *, context: bool = True) -> None:
        data: dict[str, Any] = {
            "sessionId": SESSION,
            "version": 1,
            "producer": "copilot-agent",
            "copilotVersion": version,
            "startTime": "2026-12-01T09:59:58.000Z",
            "selectedModel": "gpt-5",
        }
        if context:
            data["context"] = {"cwd": self.cwd, "gitRoot": self.cwd, "branch": "main"}
        self.add("session.start", data)

    def user(self, text: str) -> None:
        self.add("user.message", {"content": text, "attachments": []})

    def assistant(self, text: str, requests: list[dict[str, Any]] | None = None) -> None:
        self.add(
            "assistant.message",
            {"messageId": f"m{len(self.events)}", "content": text, "toolRequests": requests or []},
        )

    def tool(
        self,
        name: str,
        arguments: Any,
        *,
        success: bool = True,
        output: str = "ok",
        detailed: str | None = None,
        file_edits: list[dict[str, str]] | None = None,
        error: str | None = None,
    ) -> None:
        self.calls += 1
        call_id = f"call_{self.calls}"
        self.add(
            "tool.execution_start",
            {"toolCallId": call_id, "toolName": name, "arguments": arguments},
        )
        result: dict[str, Any] = {"content": output}
        if detailed is not None:
            result["detailedContent"] = detailed
        data: dict[str, Any] = {"toolCallId": call_id, "success": success, "result": result}
        if error:
            data["error"] = {"message": error}
            del data["result"]
        if file_edits:
            data["fileEdits"] = file_edits
        self.add("tool.execution_complete", data)

    def lines(self) -> str:
        return "".join(json.dumps(e) + "\n" for e in self.events)


def standard_log(cwd: str, *, shell: bool = True) -> Log:
    """A session that edits, creates, patches and (with `shell`) ends with an opaque call."""
    log = Log(cwd)
    log.start()
    log.user("Fix the parser\nand add docs")
    log.add("assistant.turn_start", {"turnId": "0"})
    log.add("assistant.reasoning", {"reasoningId": "r1", "content": "Look at the parser first."})
    log.assistant("I'll edit it.", [{"toolCallId": "call_1", "name": "edit", "arguments": {}}])
    log.tool("view", {"path": f"{cwd}/parser.py"}, output="1. a\n2. b")
    log.tool(
        "edit",
        {"path": f"{cwd}/parser.py", "old_str": "b", "new_str": "c"},
        detailed=EDIT_DIFF,
    )
    log.tool("create", {"path": f"{cwd}/new.py", "file_text": "x\n"}, detailed="Created new.py")
    log.tool(
        "str_replace_editor",
        {"command": "insert", "path": f"{cwd}/parser.py", "insert_line": 1, "new_str": "ins"},
    )
    log.tool("apply_patch", PATCH)
    log.tool(
        "edit",
        {"path": f"{cwd}/parser.py", "old_str": "nope", "new_str": "x"},
        success=False,
        error="No match found for old_str",
    )
    log.add("session.error", {"errorType": "rate_limit", "message": "Slow down"})
    log.add("session.truncation", {"messagesRemovedDuringTruncation": 4, "tokenLimit": 100})
    if shell:
        log.tool("bash", {"command": "ls", "description": "List"}, output="parser.py")
    return log


def write_dir_session(root: Path, log: Log, *, workspace: str | None = None) -> Path:
    folder = root / SESSION
    folder.mkdir(parents=True)
    (folder / "checkpoints").mkdir()
    if workspace is not None:
        (folder / "workspace.yaml").write_text(workspace, encoding="utf-8")
    path = folder / "events.jsonl"
    path.write_text(log.lines(), encoding="utf-8")
    return path


def parsed(path: Path) -> Run:
    return CopilotCliAdapter().parse(path)


def test_summary_metadata(tmp_path: Path) -> None:
    log = standard_log("/work/proj")
    log.add("session.title_changed", {"title": "Parser repair"})
    path = write_dir_session(tmp_path, log)
    summary = CopilotCliAdapter().summarize(path)
    assert summary is not None
    assert (summary.id, summary.session_id, summary.agent) == (
        f"copilot-cli:{SESSION}",
        SESSION,
        "copilot-cli",
    )
    assert (summary.cwd, summary.git_branch, summary.version) == ("/work/proj", "main", VERSION)
    assert summary.title == "Parser repair"
    assert summary.started_at == datetime(2026, 12, 1, 9, 59, 58, tzinfo=UTC)
    assert summary.ended_at is not None
    assert summary.ended_at > START
    assert summary.size_bytes == path.stat().st_size


def test_title_is_the_first_prompt_without_a_rename(tmp_path: Path) -> None:
    path = write_dir_session(tmp_path, standard_log("/work/proj"))
    summary = CopilotCliAdapter().summarize(path)
    assert summary is not None
    assert summary.title == "Fix the parser and add docs"


def test_workspace_yaml_fills_in_a_missing_context(tmp_path: Path) -> None:
    log = Log("/unused")
    log.start(context=False)
    log.user("hello")
    yaml = "id: x\ncwd: /work/yaml\nbranch: dev\ncreated_at: 2026-12-01T09:00:00.000Z\n"
    summary = CopilotCliAdapter().summarize(write_dir_session(tmp_path, log, workspace=yaml))
    assert summary is not None
    assert (summary.cwd, summary.git_branch) == ("/work/yaml", "dev")


def test_both_layouts_are_discovered_once_per_session(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = env / "copilot" / "session-state"
    log = Log("/work/proj")
    log.start()
    log.user("folder session")
    folder_log = write_dir_session(root, log)
    # A stale flat log of the same session loses to the folder; a folder without a log is skipped.
    (root / f"{SESSION}.jsonl").write_text(log.lines(), encoding="utf-8")
    (root / "empty-folder").mkdir()
    other = "aaaaaaaa-0000-4000-8000-000000000000"
    flat = Log("/work/legacy")
    flat.start()
    flat.events[0]["data"]["sessionId"] = other
    flat.user("flat session")
    (root / f"{other}.jsonl").write_text(flat.lines(), encoding="utf-8")

    adapter = CopilotCliAdapter()
    assert adapter.discover(root) == sorted([folder_log, root / f"{other}.jsonl"])
    monkeypatch.setitem(store.ADAPTERS, "copilot-cli", adapter)
    runs = {r.session_id: r.title for r in list_runs(Settings.from_env(), "copilot-cli")}
    assert runs == {SESSION: "folder session", other: "flat session"}


def test_a_session_with_only_errors_summarizes(tmp_path: Path) -> None:
    log = Log("/work/proj")
    log.add(
        "session.start",
        {"sessionId": SESSION, "version": 1, "producer": "x", "copilotVersion": "unknown"},
    )
    log.user("hi")
    log.add("session.truncation", {"messagesRemovedDuringTruncation": 1})
    log.add("session.error", {"errorType": "query", "message": "boom", "stack": "trace"})
    path = tmp_path / f"{SESSION}.jsonl"
    path.write_text(log.lines(), encoding="utf-8")
    run = parsed(path)
    assert [(s.kind, s.summary) for s in run.steps] == [
        ("user", "hi"),
        ("event", "Context truncated (1 messages removed)"),
        ("event", "Error: boom"),
    ]
    assert run.steps[2].status == "error"
    assert run.counts.errors == 1
    assert not run.diagnostics.version_tested


def test_steps_side_effects_and_effects(tmp_path: Path) -> None:
    run = parsed(write_dir_session(tmp_path, standard_log("/work/proj")))
    assert [(s.index, s.kind, s.tool, s.side_effects, s.status) for s in run.steps] == [
        (0, "user", None, "none", None),
        (1, "reasoning", None, "none", None),
        (2, "assistant", None, "none", None),
        (3, "tool", "view", "none", "ok"),
        (4, "tool", "edit", "files", "ok"),
        (5, "tool", "create", "files", "ok"),
        (6, "tool", "str_replace_editor", "files", "ok"),
        (7, "tool", "apply_patch", "files", "ok"),
        (8, "tool", "edit", "none", "error"),  # rejected: nothing changed
        (9, "event", None, "none", "error"),
        (10, "event", None, "none", None),
        (11, "tool", "bash", "opaque", "ok"),
    ]
    assert [
        (s.index, e.path, e.op, e.move_to, e.added, e.removed) for s in run.steps for e in s.effects
    ] == [
        (4, "/work/proj/parser.py", "update", None, 1, 1),
        (5, "/work/proj/new.py", "add", None, 1, 0),
        (6, "/work/proj/parser.py", "update", None, 1, 0),
        (7, "/work/proj/a.py", "update", None, 1, 1),
        (7, "/work/proj/docs.md", "add", None, 1, 0),
        (7, "/work/proj/c.py", "delete", None, 0, 0),
        (7, "/work/proj/d.py", "move", "/work/proj/e.py", 0, 0),
    ]
    assert run.steps[7].summary == "a.py, docs.md, c.py, d.py"
    assert run.steps[3].call_id == "call_1"
    assert len(run.steps[4].sources) == 2  # the call and its result
    assert run.steps[4].ended_at is not None
    assert (run.counts.tool_calls, run.counts.file_changes, run.counts.opaque_steps) == (7, 4, 1)
    assert run.diagnostics.version_tested
    assert run.diagnostics.unknown_entry_types == {}


def test_changes_are_exact(tmp_path: Path) -> None:
    run = parsed(write_dir_session(tmp_path, standard_log("/work/proj")))
    assert CopilotCliAdapter().changes(run) == [
        Change(4, "/work/proj/parser.py", "update", replacements=[Replacement("b", "c")]),
        Change(5, "/work/proj/new.py", "add", after="x\n"),
        Change(6, "/work/proj/parser.py", "update", hunks=[Hunk(1, (), ("ins",))]),
        Change(
            7,
            "/work/proj/a.py",
            "update",
            chunks=[PatchChunk(None, ("x",), ("y",))],
            logged_lf=True,
        ),
        Change(7, "/work/proj/docs.md", "add", after="doc\n"),
        Change(7, "/work/proj/c.py", "delete"),
        Change(7, "/work/proj/d.py", "move", move_to="/work/proj/e.py", hunks=[], logged_lf=True),
    ]


def test_a_failed_edit_changes_nothing(tmp_path: Path) -> None:
    log = Log("/work/proj")
    log.start()
    log.user("edit")
    log.tool(
        "edit",
        {"path": "/work/proj/a.py", "old_str": "q", "new_str": "r"},
        success=False,
        error="No match",
    )
    run = parsed(write_dir_session(tmp_path, log))
    step = run.steps[1]
    assert (step.status, step.side_effects, step.effects) == ("error", "none", [])
    assert CopilotCliAdapter().changes(run) == []
    detail = CopilotCliAdapter().detail(run, step)
    assert detail.result == "No match"


def test_patch_chunks_keep_anchors_markers_and_raw_lines(tmp_path: Path) -> None:
    patch = (
        "*** Begin Patch\n*** Update File: a.py\n"
        "@@ def g():\n ctx\n\n-old\n+new\n+\n"
        "@@\n+appended\n"
        "@@ tail\n-last\n+final\n*** End of File\n*** End Patch"
    )
    log = Log("/work/proj")
    log.start()
    log.tool("apply_patch", patch)
    run = parsed(write_dir_session(tmp_path, log))
    [change] = CopilotCliAdapter().changes(run)
    assert change.unreadable is None
    assert change.replacements is None
    assert change.chunks == [
        PatchChunk("def g():", ("ctx", "", "old"), ("ctx", "", "new", "")),  # "" is context
        PatchChunk(None, (), ("appended",)),  # a pure insertion needs no anchor
        PatchChunk("tail", ("last",), ("final",), end_of_file=True),
    ]
    assert [(e.added, e.removed) for e in run.steps[0].effects] == [(4, 2)]


def test_shell_files_are_named_but_the_step_stays_opaque(tmp_path: Path) -> None:
    log = Log("/work/proj")
    log.start()
    log.tool(
        "bash",
        {"command": "sed -i s/a/b/ x.py"},
        file_edits=[{"kind": "edit", "path": "/work/proj/x.py"}],
    )
    log.tool(
        "mystery",
        {"what": "ever"},
        file_edits=[{"kind": "create", "path": "/work/proj/y.py"}],
    )
    run = parsed(write_dir_session(tmp_path, log))
    assert [(s.side_effects, s.effects) for s in run.steps] == [("opaque", []), ("opaque", [])]
    assert run.steps[0].summary == "sed -i s/a/b/ x.py (changed: x.py)"
    assert run.steps[1].summary.endswith("(changed: y.py)")


def test_a_failed_call_that_committed_files_stays_opaque(tmp_path: Path) -> None:
    log = Log("/work/proj")
    log.start()
    log.tool(
        "edit",
        {"path": "/work/proj/a.py", "old_str": "q", "new_str": "r"},
        success=False,
        error="Second step failed",
        file_edits=[{"kind": "edit", "path": "/work/proj/a.py"}],
    )
    run = parsed(write_dir_session(tmp_path, log))
    step = run.steps[0]
    assert (step.status, step.side_effects, step.effects) == ("error", "opaque", [])
    assert step.summary.endswith("(changed: a.py)")
    assert CopilotCliAdapter().changes(run) == []


def test_a_call_without_a_result_is_opaque(tmp_path: Path) -> None:
    log = Log("/work/proj")
    log.start()
    log.add(
        "tool.execution_start",
        {"toolCallId": "c", "toolName": "edit", "arguments": {"path": "a.py", "old_str": "x"}},
    )
    run = parsed(write_dir_session(tmp_path, log))
    assert (run.steps[0].side_effects, run.steps[0].status) == ("opaque", None)
    assert any("no recorded result" in w for w in run.diagnostics.warnings)


def test_detail_shows_arguments_results_and_diffs(tmp_path: Path) -> None:
    adapter = CopilotCliAdapter()
    run = parsed(write_dir_session(tmp_path, standard_log("/work/proj")))
    edit = adapter.detail(run, run.steps[4])
    assert edit.input == {"path": "/work/proj/parser.py", "old_str": "b", "new_str": "c"}
    assert edit.result == "ok"
    assert [d.diff for d in edit.diffs] == [EDIT_DIFF]  # the CLI's own diff
    assert [r["type"] for r in edit.raw] == ["tool.execution_start", "tool.execution_complete"]

    # Without a diff in the log the diff is built from the change.
    created = adapter.detail(run, run.steps[5])
    assert [d.diff for d in created.diffs] == ["--- /dev/null\n+++ b/new.py\n@@ -0,0 +1,1 @@\n+x\n"]
    patch = adapter.detail(run, run.steps[7])
    assert patch.input == PATCH
    assert [(d.path, d.op) for d in patch.diffs] == [
        ("/work/proj/a.py", "update"),
        ("/work/proj/docs.md", "add"),
        ("/work/proj/c.py", "delete"),
        ("/work/proj/d.py", "move"),
    ]
    assert patch.diffs[0].diff == "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+y\n"

    prompt = adapter.detail(run, run.steps[0])
    assert prompt.input == "Fix the parser\nand add docs"


def test_drift_is_reported_not_fatal(tmp_path: Path) -> None:
    log = Log("/work/proj")
    log.start(version="9.0.0")
    log.user("hi")
    log.add("hologram.projected", {"x": 1})
    log.add("session.error", {"errorType": "e", "message": "m", "novelField": True})
    log.add("session.info", {"infoType": "x", "message": "m"}, surprise=1)
    path = write_dir_session(tmp_path, log)
    with path.open("a", encoding="utf-8") as f:
        f.write("{not json\n\n")
    run = parsed(path)
    drift = run.diagnostics
    assert drift.unknown_entry_types == {"hologram.projected": 1}
    assert drift.unknown_fields["session.error"] == ["novelField"]
    assert drift.unknown_fields["(envelope)"] == ["surprise"]
    assert drift.unparsable_lines == 1
    assert not drift.version_tested
    assert any("9.0.0" in w for w in drift.warnings)
    assert [s.kind for s in run.steps] == ["user", "event"]


def test_a_rewind_abandons_the_withdrawn_turn(tmp_path: Path) -> None:
    log = Log("/work/proj")
    log.start()
    log.user("first")
    log.user("withdrawn")
    log.tool("edit", {"path": "/work/proj/a.py", "old_str": "x", "new_str": "y"})
    log.add("session.snapshot_rewind", {"upToEventId": "ev-2", "eventsRemoved": 3})
    log.user("second")
    run = parsed(write_dir_session(tmp_path, log))
    assert [(s.kind, s.summary) for s in run.steps] == [
        ("user", "first"),
        ("event", "Rewound 3 events"),
        ("user", "second"),
    ]
    assert run.diagnostics.abandoned_entries == 2
    assert any("rewind" in w for w in run.diagnostics.warnings)


def test_rebuilds_files_with_ok_fidelity(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = env / "proj"
    make_repo(repo)
    # The shell call is opaque; leave it out so every file step is checkable.
    write_dir_session(env / "copilot" / "session-state", standard_log(str(repo), shell=False))
    monkeypatch.setitem(store.ADAPTERS, "copilot-cli", CopilotCliAdapter())

    settings = Settings.from_env()
    run = load_run(settings, resolve(settings, f"copilot-cli:{SESSION[:8]}"))
    recon = load_reconstruction(run, settings, None)

    assert {s.index: s.status for s in recon.steps} == {4: "ok", 5: "ok", 6: "ok", 7: "ok"}
    assert all(c.ok for c in recon.checks)
    blobs = BlobStore(env / "home" / "blobs")
    latest = {v.path: v for v in recon.versions}
    assert {p: blobs.get(v.blob) if v.blob else None for p, v in latest.items()} == {
        "parser.py": "a\nins\nc\n",
        "new.py": "x\n",
        "a.py": "y\n",
        "docs.md": "doc\n",
        "c.py": None,
        "d.py": None,
        "e.py": "d\n",
    }


def rebuilt(
    env: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str], patches: list[str]
) -> dict[str, str | None]:
    """Rebuilds a session of `apply_patch` calls over a repository; returns the final files,
    after checking every step came out exact."""
    repo = env / "proj"
    make_repo(repo, files)
    log = Log(str(repo))
    log.start()
    for patch in patches:
        log.tool("apply_patch", f"*** Begin Patch\n{patch}\n*** End Patch")
    write_dir_session(env / "copilot" / "session-state", log)
    monkeypatch.setitem(store.ADAPTERS, "copilot-cli", CopilotCliAdapter())
    settings = Settings.from_env()
    run = load_run(settings, resolve(settings, f"copilot-cli:{SESSION[:8]}"))
    recon = load_reconstruction(run, settings, None)
    assert {s.status for s in recon.steps} == {"ok"}
    assert all(c.ok for c in recon.checks)
    blobs = BlobStore(env / "home" / "blobs")
    latest = {v.path: v for v in recon.versions}
    return {p: blobs.get(v.blob) if v.blob else None for p, v in latest.items()}


def test_patch_anchor_picks_the_repeated_line_it_names(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = "def {}():\n    x = 1\n    return x\n"
    files = {"m.py": body.format("f") + body.format("g")}
    patch = "*** Update File: m.py\n@@ def g():\n-    x = 1\n+    x = 2"
    assert rebuilt(env, monkeypatch, files, [patch]) == {
        "m.py": body.format("f") + "def g():\n    x = 2\n    return x\n"
    }


def test_patch_end_of_file_chunk_matches_the_end(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch = "*** Update File: t.txt\n@@\n-a\n-b\n+c\n*** End of File"
    assert rebuilt(env, monkeypatch, {"t.txt": "a\nb\na\nb\n"}, [patch]) == {"t.txt": "a\nb\nc\n"}


def test_patch_pure_insertion_appends_without_an_anchor(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch = "*** Update File: t.txt\n@@\n+three"
    assert rebuilt(env, monkeypatch, {"t.txt": "one\ntwo\n"}, [patch]) == {
        "t.txt": "one\ntwo\nthree\n"
    }


def test_patch_applies_to_a_crlf_file_and_keeps_its_line_endings(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch = "*** Update File: w.txt\n@@\n p\n-q\n+Q\n+extra\n r"
    assert rebuilt(env, monkeypatch, {"w.txt": "p\r\nq\r\nr\r\n"}, [patch]) == {
        "w.txt": "p\r\nQ\r\nextra\r\nr\r\n"
    }


def test_unexpected_shapes_never_raise(tmp_path: Path) -> None:
    log = Log("/work/proj")
    log.add(
        "session.start",
        {
            "sessionId": 5,
            "version": 1,
            "producer": "x",
            "copilotVersion": 12,
            "context": {"cwd": ["/work"], "branch": {"a": 1}},
        },
    )
    log.add("user.message", {"content": 7})
    log.user("real prompt")
    log.add("session.title_changed", {"title": {"a": 1}})
    log.add("session.snapshot_rewind", {"upToEventId": {"a": 1}, "eventsRemoved": 1})
    log.add("session.snapshot_rewind", {"eventIds": [["x"], "ev-1", 4], "eventsRemoved": 1})
    path = write_dir_session(tmp_path, log)
    summary = CopilotCliAdapter().summarize(path)
    assert summary is not None
    assert (summary.session_id, summary.cwd, summary.version) == (SESSION, None, None)
    assert summary.title == "real prompt"
    run = parsed(path)
    assert {"cwd", "copilot_version", "session_id", "rewind_from", "rewind_ids"} <= set(
        run.diagnostics.missing_fields
    )
    assert [s.kind for s in run.steps] == ["user", "event", "event"]
