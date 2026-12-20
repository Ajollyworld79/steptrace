"""The Gemini CLI adapter: record replay, file diffs, subagents and rebuilding files."""

import difflib
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from steptrace import store
from steptrace.adapters.base import StepDetail
from steptrace.adapters.gemini import GeminiAdapter
from steptrace.blobs import BlobStore
from steptrace.model import Run
from steptrace.reconstruct import load_reconstruction
from steptrace.store import Settings, list_runs, load_run, resolve
from tests.gitutil import make_repo

SESSION = "11111111-aaaa-4bbb-8ccc-dddddddddddd"
ADAPTER = GeminiAdapter()
NEW_EOL = "\r\n" if sys.platform == "win32" else "\n"
"""Gemini writes new files with the OS's line ending; tmp paths here are Windows paths
on Windows."""


def ts(minute: int, second: int = 0) -> str:
    return f"2026-12-01T10:{minute:02d}:{second:02d}.000Z"


def meta(session: str = SESSION, **extra: Any) -> dict[str, Any]:
    return {
        "sessionId": session,
        "projectHash": "h" * 64,
        "startTime": ts(0),
        "lastUpdated": ts(0),
        "kind": "main",
        **extra,
    }


def user(msg_id: str, text: str, minute: int = 1) -> dict[str, Any]:
    return {"id": msg_id, "timestamp": ts(minute), "type": "user", "content": [{"text": text}]}


def gemini(msg_id: str, text: str = "", minute: int = 2, **extra: Any) -> dict[str, Any]:
    return {
        "id": msg_id,
        "timestamp": ts(minute),
        "type": "gemini",
        "content": text,
        "model": "gemini-3",
        **extra,
    }


def call(
    call_id: str,
    name: str,
    args: dict[str, Any],
    *,
    status: str = "success",
    output: str = "ok",
    display: Any = None,
    minute: int = 2,
) -> dict[str, Any]:
    done = status in ("success", "error", "cancelled")
    return {
        "id": call_id,
        "name": name,
        "args": args,
        "result": (
            [{"functionResponse": {"id": call_id, "name": name, "response": {"output": output}}}]
            if done
            else None
        ),
        "status": status,
        "timestamp": ts(minute, 1),
        "displayName": name,
        "description": "",
        "resultDisplay": display if display is not None else output,
    }


def file_diff(path: str, before: str | None, after: str) -> dict[str, Any]:
    patch = difflib.unified_diff(
        (before or "").splitlines(keepends=True), after.splitlines(keepends=True), path, path
    )
    return {
        "fileDiff": f"Index: {path}\n" + "".join(patch),
        "fileName": Path(path).name,
        "filePath": path,
        # Gemini logs "" (not null) as the original content of a file it creates.
        "originalContent": "" if before is None else before,
        "newContent": after,
        "isNewFile": before is None,
    }


def jsonl(*records: dict[str, Any]) -> str:
    return "".join(json.dumps(r) + "\n" for r in records)


def chats(root: Path, project: str = "proj") -> Path:
    path = root / project / "chats"
    path.mkdir(parents=True, exist_ok=True)
    return path


def write_log(
    root: Path, *records: dict[str, Any], name: str = "session-2026-12-01T10-00-11111111"
) -> Path:
    path = chats(root) / f"{name}.jsonl"
    path.write_text(jsonl(*records), encoding="utf-8")
    return path


def edit_session(repo: Path) -> list[dict[str, Any]]:
    """A prompt; an edit logged twice (running, then finished); a new file, a shell command
    and a read; a closing message."""
    app, new = str(repo / "app.py"), str(repo / "new.txt")
    running = call("c1", "replace", {"file_path": app}, status="executing", minute=2)
    done = call(
        "c1",
        "replace",
        {"file_path": app, "old_string": "b", "new_string": "B"},
        display=file_diff(app, "a\nb\n", "a\nB\n"),
        minute=2,
    )
    return [
        meta(),
        {"$set": {"messages": []}},
        user("u1", "Capitalise b in app.py"),
        {"$set": {"lastUpdated": ts(1)}},
        gemini(
            "g1",
            thoughts=[{"subject": "Plan", "description": "edit app.py", "timestamp": ts(2)}],
            toolCalls=[running],
        ),
        gemini(
            "g1",
            thoughts=[{"subject": "Plan", "description": "edit app.py", "timestamp": ts(2)}],
            toolCalls=[done],
        ),
        gemini(
            "g2",
            minute=3,
            toolCalls=[
                call(
                    "c2",
                    "write_file",
                    {"file_path": new, "content": "hello\n"},
                    display=file_diff(new, None, "hello\n"),
                    minute=3,
                ),
                call("c3", "run_shell_command", {"command": "make"}, minute=3),
                call("c4", "read_file", {"file_path": app}, output="a\nB\n", minute=3),
            ],
        ),
        gemini("g3", "All done.", minute=4),
        {"id": "i1", "timestamp": ts(5), "type": "info", "content": "Chat saved"},
        {"$set": {"summary": "Capitalise b", "lastUpdated": ts(6)}},
    ]


def replay_steps(path: Path) -> list[tuple[str, str | None, str]]:
    run = ADAPTER.parse(path)
    return [(s.kind, s.tool, s.summary) for s in run.steps]


def test_summary_reads_metadata_from_head_and_tail(tmp_path: Path) -> None:
    root = tmp_path / "tmp"
    path = write_log(root, *edit_session(tmp_path / "repo"))
    (root / "proj" / ".project_root").write_text(f"{tmp_path / 'repo'}\n", encoding="utf-8")
    summary = ADAPTER.summarize(path)
    assert summary is not None
    assert (summary.id, summary.agent, summary.session_id) == (
        f"gemini:{SESSION}",
        "gemini",
        SESSION,
    )
    assert summary.title == "Capitalise b"  # the summary, not the first prompt
    assert summary.cwd == str(tmp_path / "repo")
    assert summary.started_at == datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    assert summary.ended_at == datetime(2026, 12, 1, 10, 6, tzinfo=UTC)
    assert (summary.parent_session_id, summary.thread_source) == (None, None)
    assert ADAPTER.discover(root) == [path]


def test_title_falls_back_to_the_first_prompt(tmp_path: Path) -> None:
    path = write_log(tmp_path, meta(), user("u1", "Explain\nthe  parser"), gemini("g1", "ok"))
    summary = ADAPTER.summarize(path)
    assert summary is not None
    assert summary.title == "Explain the parser"
    assert summary.ended_at == datetime(2026, 12, 1, 10, 2, tzinfo=UTC)  # the last message


def test_cwd_from_the_project_registry_or_the_project_hash(tmp_path: Path) -> None:
    gemini_home = tmp_path / ".gemini"
    registry = {"projects": {"/work/app": "app", "/work/old": "irrelevant"}}
    (gemini_home / "projects.json").parent.mkdir(parents=True)
    (gemini_home / "projects.json").write_text(json.dumps(registry), encoding="utf-8")
    root = gemini_home / "tmp"
    slug_dir = chats(root, "app")
    (slug_dir / "session-a.jsonl").write_text(jsonl(meta()), encoding="utf-8")
    old_hash = hashlib.sha256(b"/work/old").hexdigest()
    old_dir = chats(root, old_hash)
    (old_dir / "session-b.jsonl").write_text(
        jsonl(meta("22222222-aaaa-4bbb-8ccc-dddddddddddd", projectHash=old_hash)),
        encoding="utf-8",
    )
    cwds = {
        p.parent.parent.name: s.cwd
        for p in ADAPTER.discover(root)
        if (s := ADAPTER.summarize(p)) is not None
    }
    assert cwds == {"app": "/work/app", old_hash: "/work/old"}


def test_steps_side_effects_and_effects(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    path = write_log(tmp_path / "tmp", *edit_session(repo))
    run = ADAPTER.parse(path)
    app, new = str(repo / "app.py"), str(repo / "new.txt")
    assert [(s.kind, s.tool, s.side_effects, s.status) for s in run.steps] == [
        ("user", None, "none", None),
        ("reasoning", None, "none", None),
        ("tool", "replace", "files", "ok"),  # g1 was re-recorded: one message, finished
        ("tool", "write_file", "files", "ok"),
        ("tool", "run_shell_command", "opaque", "ok"),
        ("tool", "read_file", "none", "ok"),
        ("assistant", None, "none", None),
        ("event", None, "none", None),
    ]
    edit, write = run.steps[2], run.steps[3]
    assert edit.call_id == "c1"
    assert edit.summary == app
    assert [(e.path, e.op, e.before_known, e.after_known) for e in edit.effects] == [
        (app, "update", True, True)
    ]
    assert [(e.path, e.op, e.added, e.removed) for e in write.effects] == [(new, "add", 1, 0)]
    assert run.steps[1].summary == "Plan: edit app.py"
    assert run.steps[7].summary == "info: Chat saved"
    assert (run.counts.file_changes, run.counts.opaque_steps) == (2, 1)
    assert run.diagnostics.version_tested
    assert run.diagnostics.unknown_entry_types == {}
    assert run.diagnostics.unknown_fields == {}


def test_changes_are_exact_full_writes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    run = ADAPTER.parse(write_log(tmp_path / "tmp", *edit_session(repo)))
    changes = ADAPTER.changes(run)
    assert [(c.step, c.path, c.op, c.before, c.after, c.hunks, c.unreadable) for c in changes] == [
        (2, str(repo / "app.py"), "update", "a\nb\n", "a\nB\n", None, None),
        (3, str(repo / "new.txt"), "add", None, f"hello{NEW_EOL}", None, None),
    ]


def test_replay_applies_set_patch_and_rewind(tmp_path: Path) -> None:
    first = call("c1", "read_file", {"file_path": "x"}, status="executing")
    path = write_log(
        tmp_path,
        meta(),
        {"$set": {"messages": [user("u0", "stale history")]}},  # replaced by the next $set
        {
            "$set": {
                "messages": [user("u1", "first prompt"), gemini("g1", "draft", toolCalls=[first])]
            }
        },
        {
            "$patch": {
                "id": "g1",
                "content": "final answer",
                "toolCalls": [
                    {
                        "id": "c1",
                        "result": [
                            {
                                "functionResponse": {
                                    "id": "c1",
                                    "name": "read_file",
                                    "response": {"output": "patched output"},
                                }
                            }
                        ],
                    }
                ],
            }
        },
        user("u2", "second prompt", 3),
        gemini("g2", "second answer", 4),
        user("u3", "third prompt", 5),
        gemini("g3", "third answer", 6),
        {
            "$patch": {
                "removeIds": ["g2"],
                "updates": [{"id": "u3", "content": [{"text": "edited third"}]}],
            }
        },
        {"$rewindTo": "u3"},
        user("u4", "after the rewind", 7),
    )
    run = ADAPTER.parse(path)
    assert [(s.kind, s.summary) for s in run.steps] == [
        ("user", "first prompt"),
        ("assistant", "final answer"),
        ("tool", "x"),
        ("user", "second prompt"),
        ("user", "after the rewind"),
    ]
    # The patched result reaches the step detail.
    detail = ADAPTER.detail(run, run.steps[2])
    assert detail.result == "patched output"
    # The stale u0 was replaced, g2 was removed, then u3 and g3 rewound.
    assert run.diagnostics.abandoned_entries == 4


def test_order_ids_move_messages_to_the_end(tmp_path: Path) -> None:
    path = write_log(
        tmp_path,
        meta(),
        user("u1", "one"),
        user("u2", "two", 2),
        user("u3", "three", 3),
        {"$patch": {"orderIds": ["u1", "missing"]}},
    )
    assert [s.summary for s in ADAPTER.parse(path).steps] == ["two", "three", "one"]


def test_edits_in_messages_that_left_the_conversation_still_happened(tmp_path: Path) -> None:
    app = str(tmp_path / "app.py")

    def edit(call_id: str, before: str, after: str) -> dict[str, Any]:
        return call(call_id, "replace", {"file_path": app}, display=file_diff(app, before, after))

    path = write_log(
        tmp_path / "tmp",
        meta(),
        user("u1", "go"),
        gemini("g1", "one", toolCalls=[edit("c1", "a\n", "b\n")]),
        gemini("g2", "two", minute=3, toolCalls=[edit("c2", "b\n", "c\n")]),
        gemini("g3", "three", minute=4, toolCalls=[edit("c3", "c\n", "d\n")]),
        {"$rewindTo": "g2"},  # g2 and g3 leave the conversation
        user("u2", "next", 5),
        # The compressed history replaces everything before it.
        {"$set": {"messages": [user("u2", "next", 5), user("u3", "later", 6)]}},
        gemini("g4", toolCalls=[edit("c4", "d\n", "e\n")], minute=7),
        {"$patch": {"removeIds": ["g4"]}},  # an aborted turn is removed, its edit was written
    )
    run = ADAPTER.parse(path)
    assert [(s.kind, s.call_id, s.summary.startswith("(withdrawn")) for s in run.steps] == [
        ("tool", "c1", True),  # g1 was dropped by the replaced history
        ("tool", "c2", True),
        ("tool", "c3", True),
        ("user", None, False),
        ("user", None, False),
        ("tool", "c4", True),
    ]
    assert all(s.effects for s in run.steps if s.kind == "tool")
    assert run.diagnostics.abandoned_entries == 5
    assert not run.diagnostics.warnings
    assert [(c.step, c.before, c.after) for c in ADAPTER.changes(run)] == [
        (0, "a\n", "b\n"),
        (1, "b\n", "c\n"),
        (2, "c\n", "d\n"),
        (5, "d\n", "e\n"),
    ]
    assert [(d.op, "b" in d.diff) for d in ADAPTER.detail(run, run.steps[0]).diffs] == [
        ("update", True)
    ]


def test_a_created_file_has_no_before_and_gets_a_windows_line_ending(tmp_path: Path) -> None:
    posix, windows = "/work/new.txt", "C:\\work\\new.txt"
    path = write_log(
        tmp_path / "tmp",
        meta(),
        gemini(
            "g1",
            toolCalls=[
                call("c1", "write_file", {}, display=file_diff(posix, None, "a\nb\n")),
                call("c2", "write_file", {}, display=file_diff(windows, None, "a\nb\n")),
            ],
        ),
    )
    run = ADAPTER.parse(path)
    assert [(e.op, e.before_known) for s in run.steps for e in s.effects] == [
        ("add", False),
        ("add", False),
    ]
    assert [(c.before, c.after, c.logged_lf) for c in ADAPTER.changes(run)] == [
        (None, "a\nb\n", True),
        (None, "a\r\nb\r\n", True),
    ]


def test_replace_with_an_empty_old_string_creates_the_file(tmp_path: Path) -> None:
    new = str(tmp_path / "made.txt")
    args = {"file_path": new, "old_string": "", "new_string": "x\ny\n"}
    path = write_log(
        tmp_path / "tmp",
        meta(),
        gemini("g1", toolCalls=[call("c1", "replace", args, output="Created new file")]),
    )
    run = ADAPTER.parse(path)
    [step] = run.steps
    assert (step.side_effects, step.status) == ("files", "ok")
    assert [(e.path, e.op, e.added, e.before_known) for e in step.effects] == [
        (new, "add", 2, False)
    ]
    [change] = ADAPTER.changes(run)
    assert (change.op, change.before, change.after, change.unreadable) == (
        "add",
        None,
        f"x{NEW_EOL}y{NEW_EOL}",
        None,
    )
    assert ADAPTER.detail(run, step).diffs[0].diff.startswith("--- /dev/null")


def test_a_cancelled_call_that_shows_its_own_file_diff_changed_the_file(tmp_path: Path) -> None:
    app = str(tmp_path / "app.py")
    path = write_log(
        tmp_path / "tmp",
        meta(),
        gemini(
            "g1",
            toolCalls=[
                call(
                    "c1",
                    "write_file",
                    {"file_path": app},
                    status="cancelled",
                    display=file_diff(app, "a\n", "b\n"),
                )
            ],
        ),
    )
    run = ADAPTER.parse(path)
    [step] = run.steps
    assert (step.side_effects, step.status, len(step.effects)) == ("files", "error", 1)
    [change] = ADAPTER.changes(run)
    assert (change.before, change.after) == ("a\n", "b\n")


def test_unexpected_shapes_are_drift_not_errors(tmp_path: Path) -> None:
    path = write_log(
        tmp_path,
        meta(),
        user("u1", "hello"),
        gemini("g1", "answer", toolCalls="not a list"),
        {"$patch": {"id": "g1", "toolCalls": {"id": "c1"}, "updates": "x", "removeIds": 7}},
        {"$patch": {"orderIds": {"u1": 1}}},
        gemini(
            "g2", toolCalls=[call("c1", "invoke_agent", {"agent_name": "x"}) | {"agentId": "s"}]
        ),
    )
    run = ADAPTER.parse(path)
    assert [(s.kind, s.sidechain) for s in run.steps] == [
        ("user", False),
        ("assistant", False),
        ("tool", False),  # agentId is the subagent it started, not a subagent step
    ]
    assert set(run.diagnostics.missing_fields) == {
        "toolCalls (not a list)",
        "$patch.toolCalls (not a list)",
        "$patch.updates (not a list)",
        "$patch.removeIds (not a list)",
        "$patch.orderIds (not a list)",
    }


def test_legacy_single_json_conversation(tmp_path: Path) -> None:
    app = str(tmp_path / "app.py")
    conversation = {
        "sessionId": SESSION,
        "projectHash": "h" * 64,
        "startTime": ts(0),
        "lastUpdated": ts(9),
        "summary": "Legacy session",
        "messages": [
            user("u1", "edit"),
            gemini(
                "g1",
                "editing",
                toolCalls=[
                    call("c1", "replace", {"file_path": app}, display=file_diff(app, "a\n", "b\n"))
                ],
            ),
        ],
    }
    path = chats(tmp_path / "tmp") / "session-2026-12-01T10-00-11111111.json"
    path.write_text(json.dumps(conversation), encoding="utf-8")
    assert ADAPTER.discover(tmp_path / "tmp") == [path]
    summary = ADAPTER.summarize(path)
    assert summary is not None
    assert (summary.title, summary.ended_at.minute if summary.ended_at else None) == (
        "Legacy session",
        9,
    )
    run = ADAPTER.parse(path)
    assert [(s.kind, s.side_effects) for s in run.steps] == [
        ("user", "none"),
        ("assistant", "none"),
        ("tool", "files"),
    ]
    [change] = ADAPTER.changes(run)
    assert (change.before, change.after) == ("a\n", "b\n")


def test_file_tool_failures_are_not_edits(tmp_path: Path) -> None:
    app = str(tmp_path / "app.py")
    path = write_log(
        tmp_path / "tmp",
        meta(),
        gemini(
            "g1",
            toolCalls=[
                call("c1", "replace", {"file_path": app}, status="error", output="no match"),
                call("c2", "write_file", {"file_path": app}, status="cancelled", output="no"),
                call("c3", "write_file", {"file_path": app}, status="executing"),
                call("c4", "replace", {"file_path": app}, output="applied"),  # no FileDiff
                call("c5", "mcp_server_tool", {}),
            ],
        ),
    )
    run = ADAPTER.parse(path)
    assert [(s.call_id, s.side_effects, s.status, s.effects) for s in run.steps] == [
        ("c1", "none", "error", []),
        ("c2", "none", "error", []),
        ("c3", "opaque", None, []),
        ("c4", "opaque", "ok", []),
        ("c5", "unknown", "ok", []),
    ]
    assert len([w for w in run.diagnostics.warnings if "c3" in w or "c4" in w]) == 2
    assert run.counts.errors == 2


def test_detail_has_input_result_diffs_and_raw(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    run = ADAPTER.parse(write_log(tmp_path / "tmp", *edit_session(repo)))
    detail = ADAPTER.detail(run, run.steps[2])
    assert detail.input == {"file_path": str(repo / "app.py"), "old_string": "b", "new_string": "B"}
    assert detail.result == "ok"
    assert [(d.path, d.op) for d in detail.diffs] == [(str(repo / "app.py"), "update")]
    assert "+B" in detail.diffs[0].diff
    assert [t["id"] for t in detail.raw[0]["toolCalls"]] == ["c1"]

    created = ADAPTER.detail(run, run.steps[3])
    assert created.diffs[0].op == "add"

    thought = ADAPTER.detail(run, run.steps[1])
    assert thought.input == "Plan: edit app.py"
    prompt: StepDetail = ADAPTER.detail(run, run.steps[0])
    assert prompt.input == "Capitalise b in app.py"
    assert ADAPTER.detail(run, run.steps[6]).input == "All done."


def test_unknown_record_types_and_fields_are_reported_not_fatal(tmp_path: Path) -> None:
    strange = {"id": "x1", "timestamp": ts(3), "type": "hologram", "content": "boo"}
    path = write_log(
        tmp_path,
        meta(),
        user("u1", "hello"),
        strange,
        {"$set": {"lastUpdated": ts(4), "newMetadata": 1}},
        {"somethingElse": True},
        {**user("u2", "again", 5), "novelField": 1},
    )
    with path.open("a", encoding="utf-8") as f:
        f.write("{not json\n")
    run = ADAPTER.parse(path)
    assert [s.summary for s in run.steps] == ["hello", "again"]
    diag = run.diagnostics
    assert diag.unknown_entry_types == {"hologram": 1, "unrecognized": 1}
    assert diag.unknown_fields == {"$set": ["newMetadata"], "user": ["novelField"]}
    assert diag.unparsable_lines == 1


def test_subagent_sessions_are_runs_with_a_parent(tmp_path: Path) -> None:
    root = tmp_path / "tmp"
    parent_dir = chats(root) / SESSION
    parent_dir.mkdir()
    sub = "33333333-aaaa-4bbb-8ccc-dddddddddddd"
    path = parent_dir / f"{sub}.jsonl"
    path.write_text(
        jsonl(
            meta(sub, kind="subagent", directories=["/work/app"]),
            {
                "$set": {
                    "subagentMetadata": {
                        "agentName": "codebase_investigator",
                        "parentSessionId": SESSION,
                        "objective": "Map the parser",
                    }
                }
            },
            user("u1", "Investigate"),
        ),
        encoding="utf-8",
    )
    assert ADAPTER.discover(root) == [path]
    summary = ADAPTER.summarize(path)
    assert summary is not None
    assert (summary.parent_session_id, summary.thread_source, summary.cwd) == (
        SESSION,
        "subagent",
        "/work/app",
    )
    assert summary.title == "Investigate"


@pytest.fixture
def registered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(store.ADAPTERS, "gemini", ADAPTER)


def test_runs_are_listed_and_rebuild_with_ok_fidelity(env: Path, registered: None) -> None:
    repo = env / "proj"
    make_repo(repo, {"app.py": "a\nb\n"})
    root = env / "gemini" / "tmp"
    write_log(root, *edit_session(repo))
    (root / "proj" / ".project_root").write_text(str(repo), encoding="utf-8")

    settings = Settings.from_env()
    [summary] = list_runs(settings, "gemini")
    assert summary.cwd == str(repo)
    run: Run = load_run(settings, resolve(settings, "gemini:1111"))
    recon = load_reconstruction(run, settings, None)

    assert recon.repo == str(repo)
    assert all(c.ok for c in recon.checks)
    assert [(c.step, c.kind) for c in recon.checks] == [(2, "before")]
    assert {s.index: s.status for s in recon.steps} == {2: "ok", 3: "ok", 4: "opaque"}
    blobs = BlobStore(env / "home" / "blobs")
    files = {v.path: blobs.get(v.blob) if v.blob else None for v in recon.versions}
    assert files == {"app.py": "a\nB\n", "new.txt": f"hello{NEW_EOL}"}


def test_a_wrong_before_content_is_caught_by_the_rebuild(env: Path, registered: None) -> None:
    repo = env / "proj"
    make_repo(repo, {"app.py": "a\nsomething else\n"})  # not what Gemini saw
    root = env / "gemini" / "tmp"
    write_log(root, *edit_session(repo))
    (root / "proj" / ".project_root").write_text(str(repo), encoding="utf-8")
    settings = Settings.from_env()
    run = load_run(settings, resolve(settings, "gemini:1111"))
    recon = load_reconstruction(run, settings, None)
    assert [(c.step, c.kind) for c in recon.checks if not c.ok] == [(2, "before")]
