"""Synthetic agent logs that mirror the real formats (Claude Code 2.1.x, Codex 0.15x)."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from steptrace.wyhash import base36, fingerprint, wyhash

CLAUDE_SESSION = "11111111-aaaa-4aaa-8aaa-111111111111"
CODEX_SESSION = "22222222-bbbb-4bbb-8bbb-222222222222"
CWD = "/tmp/demo"


def _write(path: Path, entries: list[Any], cwd: str = CWD) -> Path:
    """Writes JSONL; every `/tmp/demo` in the entries is replaced with `cwd`, escaped for
    JSON (a Windows path's backslashes would otherwise break every line)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [e if isinstance(e, str) else json.dumps(e) for e in entries]
    text = "\n".join(lines).replace(CWD, json.dumps(cwd)[1:-1]) + "\n"
    path.write_text(text, encoding="utf-8", newline="")
    return path


def _cc(kind: str, uuid: str | None, parent: str | None, ts: str, **extra: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "type": kind,
        "sessionId": CLAUDE_SESSION,
        "timestamp": f"2026-12-01T09:{ts}Z",
        "cwd": CWD,
        "gitBranch": "main",
        "version": "2.1.300",
        "isSidechain": False,
        "userType": "external",
    }
    if uuid is not None:
        entry["uuid"] = uuid
        entry["parentUuid"] = parent
    entry.update(extra)
    return entry


def _assistant(
    uuid: str, parent: str, ts: str, block: dict[str, Any], **extra: Any
) -> dict[str, Any]:
    # Claude Code writes one line per content block, sharing the message id.
    message = {"id": "msg_1", "role": "assistant", "model": "claude", "content": [block]}
    return _cc("assistant", uuid, parent, ts, message=message, **extra)


def _user(uuid: str, parent: str | None, ts: str, content: Any, **extra: Any) -> dict[str, Any]:
    return _cc("user", uuid, parent, ts, message={"role": "user", "content": content}, **extra)


def _result(tool_id: str, text: str, *, error: bool = False) -> list[dict[str, Any]]:
    return [{"type": "tool_result", "tool_use_id": tool_id, "content": text, "is_error": error}]


def write_claude_session(root: Path, cwd: str = CWD, extra: list[Any] | None = None) -> Path:
    """Expected steps (index: what):
    0 user prompt · 1 reasoning · 2 assistant text · 3 Edit parser.py (+2/-1)
    4 Bash (opaque) · 5 Write new.py (add, +2) · 6 Edit failed · 7 compaction event
    8 compaction summary · 9 sidechain text · 10 user "thanks"
    Abandoned: x1, x2 (a rewound branch with one Edit).
    """
    edit_result: dict[str, Any] = {
        "filePath": f"{CWD}/parser.py",
        "oldString": "b",
        "newString": "c\nd",
        "originalFile": "a\nb\n",
        "structuredPatch": [
            {
                "oldStart": 1,
                "oldLines": 2,
                "newStart": 1,
                "newLines": 3,
                "lines": [" a", "-b", "+c", "+d"],
            }
        ],
        "userModified": False,
        "replaceAll": False,
    }
    write_result: dict[str, Any] = {
        "type": "create",
        "filePath": f"{CWD}/new.py",
        "content": "x\ny\n",
        "structuredPatch": [],
        "originalFile": None,
    }
    entries: list[Any] = [
        {"type": "queue-operation", "operation": "enqueue", "sessionId": CLAUDE_SESSION},
        _user("u1", None, "00:00", "Fix the parser"),
        _assistant(
            "a1",
            "u1",
            "00:01",
            {"type": "thinking", "thinking": "Look at parser.py", "signature": "s"},
        ),
        _assistant("a2", "a1", "00:02", {"type": "text", "text": "I'll edit it."}),
        _assistant(
            "a3",
            "a2",
            "00:03",
            {
                "type": "tool_use",
                "id": "t1",
                "name": "Edit",
                "input": {"file_path": f"{CWD}/parser.py", "old_string": "b", "new_string": "c\nd"},
            },
        ),
        _assistant(
            "a4",
            "a3",
            "00:03",
            {
                "type": "tool_use",
                "id": "t2",
                "name": "Bash",
                "input": {"command": "pytest -q"},
            },
        ),
        # Parallel calls: t1's result hangs off a3 and is not on the active chain.
        _user("r1", "a3", "00:04", _result("t1", "Edited"), toolUseResult=edit_result),
        _user("r2", "a4", "00:05", _result("t2", "1 passed"), toolUseResult={"stdout": "1 passed"}),
        _assistant(
            "a5",
            "r2",
            "00:06",
            {
                "type": "tool_use",
                "id": "t3",
                "name": "Write",
                "input": {"file_path": f"{CWD}/new.py", "content": "x\ny\n"},
            },
        ),
        _user("r3", "a5", "00:07", _result("t3", "Created"), toolUseResult=write_result),
        _assistant(
            "a6",
            "r3",
            "00:08",
            {
                "type": "tool_use",
                "id": "t4",
                "name": "Edit",
                "input": {"file_path": f"{CWD}/parser.py", "old_string": "zzz", "new_string": "y"},
            },
        ),
        _user(
            "r4",
            "a6",
            "00:09",
            _result("t4", "String not found", error=True),
            toolUseResult="Error",
        ),
        # A rewound branch: never continued.
        _user("x1", "r4", "00:10", "Try another approach"),
        _assistant(
            "x2",
            "x1",
            "00:11",
            {
                "type": "tool_use",
                "id": "t5",
                "name": "Edit",
                "input": {"file_path": f"{CWD}/parser.py", "old_string": "a", "new_string": "q"},
            },
        ),
        {"type": "ai-title", "aiTitle": "AI title", "sessionId": CLAUDE_SESSION},
        # Compaction breaks parentUuid; logicalParentUuid keeps the chain.
        _cc("system", "c1", None, "00:12", subtype="compact_boundary", logicalParentUuid="r4"),
        _user("c2", "c1", "00:13", "Summary of earlier work", isCompactSummary=True),
        _assistant(
            "s1", "c2", "00:14", {"type": "text", "text": "Subagent says hi"}, isSidechain=True
        ),
        {"type": "brand-new-type", "sessionId": CLAUDE_SESSION},
        _user("u2", "s1", "00:15", [{"type": "text", "text": "thanks"}], newField=1),
        "{not json",
        *(extra or []),
        {"type": "custom-title", "customTitle": "Parser fix", "sessionId": CLAUDE_SESSION},
    ]
    return _write(root / "-tmp-demo" / f"{CLAUDE_SESSION}.jsonl", entries, cwd)


def _cx(kind: str, ts: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {"timestamp": f"2026-12-01T10:{ts}Z", "type": kind, "payload": payload}


def _item(ts: str, item: dict[str, Any]) -> dict[str, Any]:
    return _cx("event_msg", ts, {"type": "item_completed", "item": item})


def _call(ts: str, call_id: str, name: str, text: str) -> dict[str, Any]:
    return _cx("response_item", ts, {
        "type": "custom_tool_call", "id": f"i_{call_id}", "status": "completed",
        "call_id": call_id, "name": name, "input": text,
    })  # fmt: skip


def _output(ts: str, call_id: str, text: str) -> dict[str, Any]:
    return _cx("response_item", ts, {
        "type": "custom_tool_call_output", "id": f"o_{call_id}", "call_id": call_id, "output": text,
    })  # fmt: skip


def write_codex_session(
    root: Path,
    session_id: str = CODEX_SESSION,
    parent: str | None = None,
    cwd: str = CWD,
    commit: str = "abc123def",
) -> Path:
    """Expected steps (index: what):
    0 user · 1 reasoning · 2 apply_patch a.py · 3 file_change a.py (parent 2)
    4 exec (opaque) · 5 file_change add b.py + delete c.py (parent 4) · 6 exec_command pytest
    7 apply_patch rejected · 8 apply_patch without FileChange (opaque)
    9 file_change move d.py -> e.py (no parent) · 10 assistant · 11 compacted · 12 turn aborted
    """
    sessions = root / "sessions"
    patch = "*** Begin Patch\n*** Update File: /tmp/demo/a.py\n@@\n-x\n+y\n*** End Patch"
    entries: list[Any] = [
        _cx("session_meta", "00:00", {
            # Subagent threads keep the parent's session_id but have their own id.
            "id": session_id, "session_id": parent or session_id, "timestamp": "2026-12-01T10:00:00Z",
            **({"parent_thread_id": parent, "thread_source": "subagent"} if parent else {"thread_source": "user"}),
            "cwd": CWD, "originator": "codex_cli", "cli_version": "0.150.0", "source": "cli",
            "git": {"commit_hash": commit, "branch": "main", "repository_url": "git@x:y.git"},
        }),
        _cx("turn_context", "00:00", {"turn_id": "turn1", "cwd": CWD, "model": "gpt"}),
        _item("00:01", {"type": "UserMessage", "id": "m1", "content": [{"type": "text", "text": "Add a feature"}]}),
        _cx("response_item", "00:01", {"type": "message", "role": "developer", "content": []}),
        _item("00:02", {"type": "Reasoning", "id": "r1", "summary_text": ["Planning"], "raw_content": []}),
        _call("00:03", "c1", "apply_patch", patch),
        _item("00:04", {"type": "FileChange", "id": "f1", "status": "completed", "changes": {
            "/tmp/demo/a.py": {"type": "update", "unified_diff": "@@ -1 +1 @@\n-x\n+y\n", "move_path": None},
        }}),
        _output("00:05", "c1", "Success. Updated the following files:\nM /tmp/demo/a.py"),
        _call("00:06", "c2", "exec", "text(ALL_TOOLS.apply_patch(...))"),
        _item("00:07", {"type": "FileChange", "id": "f2", "status": "completed", "changes": {
            "/tmp/demo/b.py": {"type": "add", "content": "1\n2\n3\n"},
            "/tmp/demo/c.py": {"type": "delete", "content": "old\n"},
        }}),
        _output("00:08", "c2", "ok"),
        _cx("response_item", "00:09", {
            "type": "function_call", "id": "i_c3", "name": "exec_command", "call_id": "c3",
            # No path in here: `_write` cannot escape a Windows one inside a nested string.
            "arguments": json.dumps({"cmd": "pytest", "workdir": "."}),
        }),
        _cx("response_item", "00:10", {
            "type": "function_call_output", "id": "o_c3", "call_id": "c3",
            "output": [{"type": "input_text", "text": "2 passed"}],
        }),
        _call("00:11", "c4", "apply_patch", patch),
        _output("00:12", "c4", "apply_patch verification failed: Failed to find expected lines"),
        _call("00:13", "c5", "apply_patch", patch),
        _output("00:14", "c5", "Success"),
        _item("00:15", {"type": "FileChange", "id": "f3", "status": "completed", "changes": {
            "/tmp/demo/d.py": {"type": "update", "unified_diff": "", "move_path": "/tmp/demo/e.py"},
        }}),
        _item("00:16", {"type": "AgentMessage", "id": "m2", "content": [{"type": "text", "text": "Done"}]}),
        _item("00:16", {"type": "CommandExecution", "id": "x1", "command": ["pytest"], "status": "completed"}),
        _cx("compacted", "00:17", {"message": "summary", "replacement_history": []}),
        _cx("event_msg", "00:18", {"type": "turn_aborted", "reason": "interrupted"}),
        _cx("response_item", "00:19", {"type": "brand_new"}),
        _item("00:19", {"type": "NewItemType", "id": "n1"}),
        "{broken",
    ]  # fmt: skip
    name = f"rollout-2026-12-01T10-00-00-{session_id}.jsonl"
    log = _write(sessions / "2026" / "12" / "01" / name, entries, cwd)
    (root / "session_index.jsonl").write_text(
        json.dumps({"id": CODEX_SESSION, "thread_name": "Feature work", "updated_at": "x"}) + "\n"
    )
    return log


OMP_SESSION = "33333333-cccc-4ccc-8ccc-333333333333"
OMP_CONTINUED = "44444444-dddd-4ddd-8ddd-444444444444"
OMP_HELPER = "55555555-eeee-4eee-8eee-555555555555"


def _om(entry_id: str, parent: str | None, sec: int, message: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "message",
        "id": entry_id,
        "parentId": parent,
        "timestamp": f"2026-12-01T10:00:{sec:02d}.000Z",
        "message": message,
        "runtime": {"version": "19.7.1"},
    }


def _om_calls(*calls: tuple[str, str, dict[str, Any]], text: str = "") -> dict[str, Any]:
    content: list[dict[str, Any]] = [{"type": "text", "text": text}] if text else []
    content += [{"type": "toolCall", "id": i, "name": n, "arguments": a} for i, n, a in calls]
    return {"role": "assistant", "content": content, "model": "m", "stopReason": "toolUse"}


def _om_result(
    call_id: str, name: str, details: dict[str, Any], *, error: bool = False
) -> dict[str, Any]:
    return {
        "role": "toolResult",
        "toolCallId": call_id,
        "toolName": name,
        "content": [{"type": "text", "text": "failed" if error else "ok"}],
        "details": details,
        "isError": error,
        "timestamp": 0,
    }


def _om_head(session_id: str, sec: int, title: str, **extra: Any) -> list[dict[str, Any]]:
    return [
        {"type": "title", "v": 1, "title": title, "updatedAt": "x", "pad": "  "},
        {
            "type": "session",
            "version": 3,
            "id": session_id,
            "timestamp": f"2026-12-01T10:00:{sec:02d}.000Z",
            "cwd": CWD,
            **extra,
        },
    ]


def _ledger_ms(sec: float) -> str:
    return str(int(datetime(2026, 12, 1, 10, 0, tzinfo=UTC).timestamp() * 1000 + sec * 1000))


def _ledger_change(
    sec: float, agent: str, tool: str, path: str, before: str | None, ops: list[Any], after: str
) -> dict[str, Any]:
    return {
        "type": "change", "at": _ledger_ms(sec), "agent": agent, "tool": tool,
        "path": f"{CWD}/{path}", "base": fingerprint(before) if before is not None else None,
        "edit": ops, "sum": base36(wyhash(after.encode())),
    }  # fmt: skip


def write_omp_session(
    root: Path,
    cwd: str = CWD,
    *,
    ledger: bool = False,
    helper_in_ledger: bool = True,
    commit: str | None = None,
) -> Path:
    """Expected steps (index: what), after merging the subagent:
    0 user · 1 reasoning · 2 assistant · 3 edit parser.py (with snapshots) · 4 write new.py
    (relative path) · 5 bash (opaque) · 6 its logged change to new.py · 7 write local:// (not
    a file) · 8 failed edit · 9 task (async) · 10 Helper's edit of parser.py · 11 Helper's
    bash (opaque) · 12 edit parser.py (snapshots pruned, a pure insertion) · 13 compaction ·
    14 user "thanks". Abandoned: x1, x2 (a branch with one edit).
    A continuation session carries a copy of the Helper log (a duplicate id).

    With `ledger`, omp's change ledger also records the bash command's changes (new.py and a
    new notes.txt, replacing step 6) and Helper's `ruff --fix` dropping "d" from parser.py
    (unless `helper_in_ledger` is off), and fingerprints every edit. `commit` adds a commit
    of parser.py the agent made between Helper's work and its own last edit.
    """
    project = root / "-tmp-demo"
    stem = f"2026-12-01T10-00-00-000Z_{OMP_SESSION}"
    pruned = {"path": f"{CWD}/parser.py", "op": "update", "snapshotsPruned": True}
    entries: list[Any] = [
        *_om_head(OMP_SESSION, 0, "\ue709 Parser work"),  # omp's nerd-font icon prefix
        _om("u1", None, 1, {"role": "user", "content": [{"type": "text", "text": "Fix the parser"}]}),
        _om("a1", "u1", 2, {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "Look at parser.py"},
            {"type": "text", "text": "I'll edit it."},
            {"type": "toolCall", "id": "e1", "name": "edit", "arguments": {"input": "[parser.py#1]"}},
        ]}),
        _om("r1", "a1", 3, _om_result("e1", "edit", {
            "path": f"{CWD}/parser.py", "op": "update", "diff": " 1|a\n-2|b\n+2|c\n+3|d",
            "oldText": "a\nb\n", "newText": "a\nc\nd\n",
        })),
        _om("a2", "r1", 4, _om_calls(("w1", "write", {"path": "new.py", "content": "x\ny\n"}))),
        _om("r2", "a2", 5, _om_result("w1", "write", {})),
        _om("a3", "r2", 6, _om_calls(("b1", "bash", {"command": "pytest -q"}))),
        _om("r3", "a3", 7, _om_result("b1", "bash", {"changes": [{
            "tool": "edit", "args": {"path": f"{CWD}/new.py"},
            "inner": {"path": f"{CWD}/new.py", "diff": " 1|x\n-2|y\n+2|z"},
        }]})),
        _om("a4", "r3", 8, _om_calls(
            ("w2", "write", {"path": "local://notes.md", "content": "hi"}),
            ("e2", "edit", {"input": "bad"}),
        )),
        _om("r4", "a4", 9, _om_result("w2", "write", {})),
        _om("r5", "r4", 10, _om_result("e2", "edit", {}, error=True)),
        _om("a5", "r5", 11, _om_calls(("t1", "task", {"tasks": [{"name": "Helper", "task": "Add e"}]}))),
        _om("r6", "a5", 12, _om_result("t1", "task", {"async": {"state": "running"}})),
        _om("a6", "r6", 20, _om_calls(("e3", "edit", {"input": "[parser.py#2]"}))),
        _om("r7", "a6", 21, _om_result("e3", "edit", {**pruned, "diff": " 1|a\n+2|inserted\n 2|c"})),
        {"type": "compaction", "id": "c1", "parentId": "r7", "timestamp": "2026-12-01T10:00:22.000Z",
         "summary": "s", "firstKeptEntryId": "r7"},
        _om("x1", "u1", 23, {"role": "user", "content": "never mind"}),
        _om("x2", "x1", 24, _om_calls(("e9", "edit", {"input": "[parser.py#3]"}))),
        _om("u2", "c1", 25, {"role": "user", "content": "thanks"}),
    ]  # fmt: skip
    log = _write(project / f"{stem}.jsonl", entries, cwd)
    helper: list[Any] = [
        *_om_head(OMP_HELPER, 13, "", parentSession=str(log), forkTrigger="task"),
        _om("h1", None, 13, {"role": "user", "content": "Add e"}),
        _om("h2", "h1", 14, _om_calls(("he1", "edit", {"input": "[parser.py#4]"}))),
        _om("h3", "h2", 15, _om_result("he1", "edit", {
            "path": f"{CWD}/parser.py", "op": "update", "diff": " 3|d\n+4|e",
        })),
        _om("h4", "h3", 16, _om_calls(("hb1", "bash", {"command": "ruff check --fix"}))),
        _om("h5", "h4", 17, _om_result("hb1", "bash", {})),
    ]  # fmt: skip
    _write(project / stem / "Helper.jsonl", helper, cwd)
    if ledger:
        # What really happened: Helper's ruff dropped "d", whether or not the ledger says so.
        final = "a\ninserted\nc\ne\n"
        records: list[Any] = [
            _ledger_change(2.5, "Main", "edit", "parser.py", "a\nb\n", [[1, 1, ["c", "d"]]], "a\nc\nd\n"),
            _ledger_change(6.5, "Main", "bash", "new.py", "x\ny\n", [[1, 1, ["z"]]], "x\nz\n"),
            _ledger_change(6.6, "Main", "bash", "notes.txt", None, [[0, 0, ["hello"]]], "hello\n"),
            _ledger_change(14.5, "Helper", "edit", "parser.py", "a\nc\nd\n", [[3, 0, ["e"]]], "a\nc\nd\ne\n"),
            _ledger_change(20.5, "Main", "edit", "parser.py", final.replace("inserted\n", ""),
                           [[1, 0, ["inserted"]]], final),
        ]  # fmt: skip
        if helper_in_ledger:
            records.insert(4, _ledger_change(
                16.5, "Helper", "bash", "parser.py", "a\nc\nd\ne\n", [[2, 1, []]], "a\nc\ne\n"
            ))  # fmt: skip
        if commit:
            records.append({"type": "commit", "at": _ledger_ms(18), "agent": "Main",
                            "sha": commit, "paths": ["parser.py"]})  # fmt: skip
            records.sort(key=lambda r: int(r["at"]))
        _write(project / stem / "changes.jsonl", records, cwd)
    continued_stem = f"2026-12-02T09-00-00-000Z_{OMP_CONTINUED}"
    continued: list[Any] = [
        *_om_head(OMP_CONTINUED, 30, "Parser work", parentSession=OMP_SESSION,
                  continuationOf=OMP_SESSION),
        _om("k1", None, 31, {"role": "user", "content": "carry on"}),
    ]  # fmt: skip
    _write(project / f"{continued_stem}.jsonl", continued, cwd)
    # omp copies subagent logs into the continuation's directory.
    _write(project / continued_stem / "Helper.jsonl", helper, cwd)
    return log
