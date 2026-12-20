"""The GitHub Copilot (VS Code) adapter: replaying editor edits, placing them in the
timeline, changes made outside the chat, and rebuilding files.

The logs mirror VS Code's own (chat format 3 as a .jsonl mutation log, editing state 2).
"""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from steptrace.adapters.copilot import _cwd
from steptrace.blobs import BlobStore
from steptrace.patching import apply_range_edits
from steptrace.reconstruct import load_reconstruction
from steptrace.store import Settings, list_runs, load_run, resolve
from tests.gitutil import make_repo

SESSION = "77777777-1111-4111-8111-777777777777"
BASE = {"parser.py": "a\nb\n", "notes.md": "x \U0001f389 y\n", "a.py": "x\n"}


def _ms(minute: int) -> int:
    return int(datetime(2026, 12, 1, 10, minute, tzinfo=UTC).timestamp() * 1000)


def _range(l1: int, c1: int, l2: int, c2: int, text: str) -> dict[str, Any]:
    return {
        "range": {"startLineNumber": l1, "startColumn": c1, "endLineNumber": l2, "endColumn": c2},
        "text": text,
    }


def _uri(path: Path) -> dict[str, Any]:
    return {"$mid": 1, "fsPath": str(path), "external": path.as_uri(), "path": str(path),
            "scheme": "file"}  # fmt: skip


def _tool(call: str, tool: str, message: str, **extra: Any) -> dict[str, Any]:
    return {
        "kind": "toolInvocationSerialized",
        "toolId": tool,
        "toolCallId": call,
        "invocationMessage": {"value": message},
        "pastTenseMessage": {"value": message},
        "isConfirmed": {"type": 1},
        "isComplete": True,
        "source": {"type": "internal", "label": "Built-In"},
        **extra,
    }


def _request(n: int, text: str, response: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "requestId": f"request_{n}",
        "timestamp": _ms(n),
        "message": {"text": text, "parts": []},
        "agent": {"extensionVersion": "0.37.1", "id": "github.copilot.editsAgent"},
        "modelId": "copilot/m",
        "response": response,
    }


def write_copilot_session(storage: Path, repo: Path) -> Path:
    """Request 1: edit parser.py, run pytest, create new.py. Between requests the user adds
    a line to parser.py. Request 2: edit notes.md past an emoji and parser.py past its line
    end. Request 3 has no editing record (VS Code did not keep one): edit a.py.

    Steps: 0 user · 1 text · 2 replace · 3 parser.py · 4 terminal · 5 create · 6 new.py ·
    7 text · 8 parser.py outside the chat · 9 user · 10 replace · 11 notes.md · 12 parser.py ·
    13 user · 14 replace · 15 a.py
    """
    folder = storage / "f00d"
    (folder / "chatSessions").mkdir(parents=True)
    (folder / "workspace.json").write_text(json.dumps({"folder": repo.as_uri()}))
    parser, new, notes, a = (repo / n for n in ("parser.py", "new.py", "notes.md", "a.py"))
    requests = [
        _request(1, "Fix the parser", [
            {"value": "Looking at the parser.", "supportThemeIcons": False},
            _tool("c1", "copilot_replaceString", 'Using "Replace String in File"'),
            {"kind": "undoStop", "id": "u1"},
            {"kind": "textEditGroup", "uri": _uri(parser), "edits": [[]], "done": True},
            _tool("c2", "run_in_terminal", "Running pytest", toolSpecificData={
                "kind": "terminal", "commandLine": {"original": "pytest -q"}, "language": "sh"}),
            _tool("c3", "copilot_createFile", "Creating new.py"),
            {"kind": "undoStop", "id": "u2"},
            {"kind": "textEditGroup", "uri": _uri(new), "edits": [[]], "done": True},
            {"value": "Done."},
        ]),
        _request(2, "Tidy the notes", [
            _tool("c4", "copilot_multiReplaceString", "Editing two files"),
            {"kind": "undoStop", "id": "u3"},
            {"kind": "textEditGroup", "uri": _uri(notes), "edits": [[]], "done": True},
            {"kind": "textEditGroup", "uri": _uri(parser), "edits": [[]], "done": True},
        ]),
        _request(3, "Capitalise a.py", [
            _tool("c5", "copilot_replaceString", 'Using "Replace String in File"'),
            {"kind": "textEditGroup", "uri": _uri(a), "done": True,
             "edits": [[_range(1, 1, 1, 2, "X")]]},
        ]),
    ]  # fmt: skip
    header = {
        "version": 3,
        "sessionId": SESSION,
        "creationDate": _ms(0),
        "lastMessageDate": _ms(3),
        "customTitle": "Parser work",
        "requesterUsername": "ann",
        "responderUsername": "GitHub Copilot",
        "initialLocation": "panel",
        "requests": [],
    }
    lines = [{"kind": 0, "v": header}, {"kind": 1, "k": ["inputText"], "v": "draft"}]
    for i, request in enumerate(requests):
        response = request.pop("response")
        lines.append({"kind": 2, "k": ["requests"], "v": [request]})
        lines.append({"kind": 1, "k": ["requests", i, "response"], "v": response})
    chat = folder / "chatSessions" / f"{SESSION}.jsonl"
    chat.write_text("".join(json.dumps(line) + "\n" for line in lines))

    def op(epoch: int, path: Path, request: int, *edits: dict[str, Any]) -> dict[str, Any]:
        return {"type": "textEdit", "uri": _uri(path), "requestId": f"request_{request}",
                "epoch": epoch, "edits": list(edits)}  # fmt: skip

    def baseline(path: Path, request: int, content: str) -> list[Any]:
        key = f"{path.as_uri()}::request_{request}"
        return [key, {"requestId": f"request_{request}", "content": content, "epoch": 0}]

    timeline = {
        "checkpoints": [
            {"checkpointId": "c0", "epoch": 0, "label": "Initial State"},
            {"checkpointId": "c1", "requestId": "request_1", "epoch": 1},
            {"checkpointId": "c2", "requestId": "request_1", "undoStopId": "u1", "epoch": 2},
            {"checkpointId": "c3", "requestId": "request_1", "undoStopId": "u2", "epoch": 4},
            {"checkpointId": "c4", "requestId": "request_2", "epoch": 7},
            {"checkpointId": "c5", "requestId": "request_2", "undoStopId": "u3", "epoch": 8},
        ],
        "fileBaselines": [
            baseline(parser, 1, "a\nb\n"),
            baseline(parser, 2, "a\nc\nuser\n"),  # the user added a line between requests
            baseline(notes, 2, "x \U0001f389 y\n"),
        ],
        "operations": [
            op(3, parser, 1, _range(2, 1, 2, 2, "c")),
            {
                "type": "create",
                "uri": _uri(new),
                "requestId": "request_1",
                "epoch": 5,
                "initialContent": "",
            },
            op(6, new, 1, _range(1, 1, 1, 1, "print(1)\n")),
            # The emoji is two UTF-16 units: "y" is column 6.
            op(9, notes, 2, _range(1, 6, 1, 7, "z")),
            # Past the end of line 3: VS Code clamps the column to the line's end.
            op(10, parser, 2, _range(3, 99, 3, 99, "!")),
        ],
    }
    editing = folder / "chatEditingSessions" / SESSION
    editing.mkdir(parents=True)
    state = {"version": 2, "initialFileContents": [], "recentSnapshot": {"entries": []},
             "timeline": timeline}  # fmt: skip
    (editing / "state.json").write_text(json.dumps(state))
    # An opened chat panel without a question is not a session.
    (folder / "chatSessions" / "empty.json").write_text(json.dumps({**header, "sessionId": "e"}))
    return chat


@pytest.mark.parametrize(
    ("text", "edits", "after"),
    [
        # Columns count UTF-16 units: the emoji takes two.
        ("x \U0001f389 y", [_range(1, 6, 1, 7, "z")], "x \U0001f389 z"),
        # A column past the line's end is clamped to it, not carried into the next line.
        ("ab\ncd", [_range(1, 9, 1, 9, "!")], "ab!\ncd"),
        # Edits at the same place keep their order; ranges refer to the text before all.
        ("ab", [_range(1, 2, 1, 2, "X"), _range(1, 2, 1, 2, "Y"), _range(1, 1, 1, 2, "")], "XYb"),
        # CRLF line endings are not part of a line's columns.
        ("a\r\nb", [_range(2, 1, 2, 2, "c")], "a\r\nc"),
        # A split surrogate pair (a streamed edit cut through an emoji) survives the round trip.
        ("\U0001f3ac x", [_range(1, 1, 1, 2, "")], "\udfac x"),
    ],
)
def test_editor_edits_apply_like_vs_code(text: str, edits: list[Any], after: str) -> None:
    assert apply_range_edits(text, edits) == after


def test_session_folder_follows_the_edited_files(tmp_path: Path) -> None:
    repo = tmp_path / "now" / "shop"
    make_repo(repo, {"a.py": "x\n"})
    # A repository that still exists wins over the window's folder.
    assert _cwd([str(tmp_path / "other")], [str(repo / "a.py")]) == str(repo)
    # Moved since: the window shows the new place, the chat logged the old paths. The old
    # folder is returned, so the usual search for moved repositories finds it by name.
    old = tmp_path / "before" / "shop"
    edited = [str(old / "src" / "a.py"), str(old / "b.py")]
    assert _cwd([str(repo)], edited) == str(old)
    # No folder names them: the files' common folder.
    assert _cwd([str(tmp_path / "unrelated")], edited) == str(old)


def test_lists_and_parses_a_chat(env: Path) -> None:
    write_copilot_session(env / "vscode" / "workspaceStorage", env / "proj")
    [summary] = list_runs(Settings.from_env())
    assert (summary.id, summary.title, summary.cwd, summary.version) == (
        f"copilot:{SESSION}",
        "Parser work",
        str(env / "proj"),
        "0.37.1",
    )
    run = load_run(Settings.from_env(), summary)
    shown = [(s.kind, s.tool, s.side_effects, s.parent) for s in run.steps]
    assert shown == [
        ("user", None, "none", None),
        ("assistant", None, "none", None),
        ("tool", "copilot_replaceString", "none", None),
        ("file_change", "copilot_replaceString", "files", 2),
        ("tool", "run_in_terminal", "opaque", None),
        ("tool", "copilot_createFile", "none", None),
        ("file_change", "copilot_createFile", "files", 5),
        ("assistant", None, "none", None),
        ("file_change", None, "files", None),
        ("user", None, "none", None),
        ("tool", "copilot_multiReplaceString", "none", None),
        ("file_change", "copilot_multiReplaceString", "files", 10),
        ("file_change", "copilot_multiReplaceString", "files", 10),
        ("user", None, "none", None),
        ("tool", "copilot_replaceString", "none", None),
        ("file_change", "copilot_replaceString", "files", 14),
    ]
    assert run.steps[4].summary == "pytest -q"
    assert run.steps[8].summary.startswith("Changed outside the chat")
    assert not run.diagnostics.unknown_entry_types
    assert not run.diagnostics.unknown_fields


def test_rebuilds_the_files(env: Path) -> None:
    repo = env / "proj"
    make_repo(repo, BASE)
    write_copilot_session(env / "vscode" / "workspaceStorage", repo)
    settings = Settings.from_env()
    run = load_run(settings, resolve(settings, "77777777"))
    recon = load_reconstruction(run, settings, None)

    assert all(c.ok for c in recon.checks)
    assert {s.index: s.status for s in recon.steps if s.index != 4} == {
        3: "ok",
        6: "ok",
        8: "ok",
        11: "ok",
        12: "ok",
        15: "ok",
    }
    blobs = BlobStore(env / "home" / "blobs")
    latest = {v.path: blobs.get(v.blob) if v.blob else None for v in recon.versions}
    assert latest == {
        "parser.py": "a\nc\nuser!\n",
        "new.py": "print(1)\n",
        "notes.md": "x \U0001f389 z\n",
        "a.py": "X\n",
    }


def test_reports_unknown_part_kinds(env: Path) -> None:
    chat = write_copilot_session(env / "vscode" / "workspaceStorage", env / "proj")
    with chat.open("a") as f:
        f.write(json.dumps({"kind": 2, "k": ["requests", 2, "response"],
                            "v": [{"kind": "brandNewPart"}]}) + "\n")  # fmt: skip
    settings = Settings.from_env()
    run = load_run(settings, resolve(settings, "77777777"))
    assert run.diagnostics.unknown_entry_types == {"brandNewPart": 1}
