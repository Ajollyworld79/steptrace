"""GitHub Copilot CLI adapter: <COPILOT_HOME or ~/.copilot>/session-state/<session>/events.jsonl.

Older versions wrote one flat `session-state/<session>.jsonl` instead; both layouts are read.
Every line is an event `{type, id, timestamp, parentId, data}` (the schema github/copilot-sdk
generates). A tool call is a `tool.execution_start` (toolName, arguments) joined by `toolCallId`
to its `tool.execution_complete` (success, result, fileEdits). The edit tools log their
arguments only: `edit` (path, old_str, new_str) is an exact replacement, `create` (path,
file_text) a whole-file write, `apply_patch` carries a `*** Begin Patch` patch as a raw string
and `str_replace_editor` the older create/str_replace/insert commands. Shell tools are opaque;
`fileEdits` on their results names the files they touched. `session.snapshot_rewind` withdraws
earlier events; those are counted as abandoned.
"""

import difflib
import posixpath
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Literal

from steptrace.adapters.base import (
    Change,
    FileDiff,
    Line,
    StepDetail,
    Truth,
    file_size,
    head_objects,
    iter_lines,
    parse_json,
    read_line,
    tail_objects,
)
from steptrace.adapters.spec import DriftTracker, load_spec
from steptrace.adapters.text import (
    content_to_diff,
    count_diff_lines,
    count_lines,
    display_path,
    one_line,
    summarize_input,
    truncate_strings,
)
from steptrace.model import (
    Agent,
    FileEffect,
    Run,
    RunSummary,
    SideEffects,
    SourceRef,
    Step,
    count_steps,
)
from steptrace.patching import Hunk, PatchChunk, Replacement

SPEC = "copilot_cli"
LOG_NAME = "events.jsonl"
HEAD_LINES = 400
ENVELOPE = "(envelope)"
INPUT_SUMMARY_KEYS = (
    "command", "path", "file_path", "pattern", "query", "url", "description", "prompt",
    "skill", "intent",
)  # fmt: skip
SHOWN_EDITS = 3
"""How many `fileEdits` paths a step's summary names."""
_DIFF_START = re.compile(r"^(@@ |--- |diff --git )", re.MULTILINE)

type Op = Literal["add", "update", "delete", "move"]


def _ref(line: Line) -> SourceRef:
    return SourceRef(line=line.number, offset=line.offset, length=line.length)


def _ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _text(tracker: DriftTracker, obj: dict[str, Any], key: str) -> str | None:
    """A string field; anything else is drift (reported as missing) and reads as absent."""
    value = tracker.get(obj, key)
    if value is None or isinstance(value, str):
        return value
    tracker.missing[key] += 1
    return None


def _data(obj: dict[str, Any]) -> dict[str, Any]:
    data = obj.get("data")
    return data if isinstance(data, dict) else {}


def _workspace(path: Path) -> dict[str, str]:
    """Top-level `key: value` pairs of the session folder's workspace.yaml."""
    if path.name != LOG_NAME:
        return {}
    try:
        text = (path.parent / "workspace.yaml").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    out: dict[str, str] = {}
    for raw in text.splitlines():
        key, sep, value = raw.partition(":")
        value = value.strip().strip("\"'")
        if sep and value and not key.startswith((" ", "#")):
            out[key.strip()] = value
    return out


def _absolute(path: str, cwd: str | None) -> str:
    if not cwd or PurePosixPath(path).is_absolute() or PureWindowsPath(path).is_absolute():
        return path
    if "\\" in cwd:
        return str(PureWindowsPath(cwd, path))
    return posixpath.normpath(posixpath.join(cwd, path))


@dataclass
class _Op:
    """One file's change made by a tool call, read from the call's arguments."""

    path: str
    op: Op
    move_to: str | None = None
    replacements: list[Replacement] | None = None
    hunks: list[Hunk] | None = None
    chunks: list[PatchChunk] | None = None
    logged_lf: bool = False
    after: str | None = None
    added: int = 0
    removed: int = 0
    unreadable: str | None = None


@dataclass
class _Event:
    line: Line
    obj: dict[str, Any]
    kind: str
    id: str | None


@dataclass
class _Parse:
    events: list[_Event] = field(default_factory=list)
    completes: dict[str, _Event] = field(default_factory=dict)
    removed: set[int] = field(default_factory=set)
    """Positions in `events` withdrawn by a rewind."""


class CopilotCliAdapter:
    agent: Agent = "copilot-cli"
    spec_name = SPEC

    def discover(self, root: Path) -> list[Path]:
        found = {p.parent.name: p for p in root.glob(f"*/{LOG_NAME}")}
        for flat in root.glob("*.jsonl"):
            found.setdefault(flat.stem, flat)  # a session folder wins over a stale flat log
        return sorted(found.values())

    def summarize(self, path: Path) -> RunSummary | None:
        return self._summarize(path, DriftTracker(load_spec(SPEC)))

    @staticmethod
    def _summarize(path: Path, tracker: DriftTracker) -> RunSummary | None:
        workspace = _workspace(path)
        session_id = cwd = branch = version = title = None
        started: datetime | None = None
        seen = False
        for obj in head_objects(path, HEAD_LINES):
            kind = obj.get("type")
            if not isinstance(kind, str):
                continue
            seen = True
            data = _data(obj)
            started = started or _ts(tracker.get(obj, "timestamp"))
            if kind in ("session.start", "session.resume", "session.context_changed"):
                cwd = cwd or _text(tracker, data, "cwd")
                branch = branch or _text(tracker, data, "git_branch")
            if kind == "session.start":
                session_id = session_id or _text(tracker, data, "session_id")
                version = version or _text(tracker, data, "copilot_version")
                started = _ts(tracker.get(data, "started")) or started
            if title is None and kind == "user.message":
                text = (_text(tracker, data, "content") or "").strip()
                title = one_line(text, 120) if text else None
        if not seen:
            return None
        ended = None
        for obj in tail_objects(path):
            ended = _ts(tracker.get(obj, "timestamp")) or ended
            if obj.get("type") == "session.title_changed":
                title = _text(tracker, _data(obj), "title") or title
        session_id = session_id or workspace.get("id")
        session_id = session_id or (path.parent.name if path.name == LOG_NAME else path.stem)
        return RunSummary(
            id=f"copilot-cli:{session_id}",
            agent="copilot-cli",
            session_id=session_id,
            source_path=str(path),
            size_bytes=file_size(path),
            title=title,
            cwd=cwd or workspace.get("cwd"),
            started_at=started or _ts(workspace.get("created_at")),
            ended_at=ended or started,
            version=version,
            git_branch=branch or workspace.get("branch"),
        )

    def parse(self, path: Path) -> Run:
        spec = load_spec(SPEC)
        tracker = DriftTracker(spec)
        summary = self._summarize(path, tracker)
        if summary is None:
            raise ValueError(f"{path} has no Copilot CLI events")
        parsed = self._read(path, tracker)
        abandoned = self._rewind(parsed, tracker)

        steps: list[Step] = []
        for position, event in enumerate(parsed.events):
            if position not in parsed.removed:
                steps.extend(self._steps_for(event, parsed, tracker, summary.cwd, len(steps)))
        return Run(
            **summary.model_dump(),
            steps=steps,
            counts=count_steps(steps),
            diagnostics=tracker.diagnostics(summary.version, abandoned),
        )

    def _read(self, path: Path, tracker: DriftTracker) -> _Parse:
        parsed = _Parse()
        envelope = tracker.spec.known_fields.get(ENVELOPE, frozenset())
        for line in iter_lines(path):
            obj = parse_json(line.raw)
            if obj is None:
                if line.raw.strip():
                    tracker.unparsable += 1
                continue
            kind = obj.get("type")
            if not isinstance(kind, str):
                tracker.missing["type"] += 1
                continue
            if obj.get("checkpoint"):
                continue  # a replay copy of earlier history
            data = obj.get("data")
            tracker.observe(kind, data if isinstance(data, dict) else {})
            if envelope and (extra := obj.keys() - envelope):
                tracker.unknown_fields[ENVELOPE].update(extra)
            event_id = tracker.get(obj, "event_id")
            event = _Event(line, obj, kind, event_id if isinstance(event_id, str) else None)
            parsed.events.append(event)
            if kind == "tool.execution_complete":
                call_id = tracker.get(_data(obj), "tool_call_id")
                if isinstance(call_id, str):
                    parsed.completes[call_id] = event
        return parsed

    @staticmethod
    def _rewind(parsed: _Parse, tracker: DriftTracker) -> int:
        """Marks the events each `session.snapshot_rewind` withdrew; returns how many steps."""
        position_of = {e.id: i for i, e in enumerate(parsed.events) if e.id}
        for i, event in enumerate(parsed.events):
            if event.kind != "session.snapshot_rewind":
                continue
            data = _data(event.obj)
            ids = tracker.get(data, "rewind_ids")
            if isinstance(ids, list) and ids:
                names = [x for x in ids if isinstance(x, str)]
                if len(names) != len(ids):
                    tracker.missing["rewind_ids"] += 1
                parsed.removed.update(position_of[x] for x in names if x in position_of)
            else:
                start = tracker.get(data, "rewind_from")
                if start is not None and not isinstance(start, str):
                    tracker.missing["rewind_from"] += 1
                first = position_of.get(start) if isinstance(start, str) else None
                if first is not None:
                    parsed.removed.update(range(first, i))
        withdrawn = [parsed.events[i] for i in parsed.removed]
        edits = sum(
            1
            for e in withdrawn
            if e.kind == "tool.execution_start"
            and tracker.spec.classify_tool(str(tracker.get(_data(e.obj), "tool_name"))) == "files"
        )
        if edits:
            tracker.warnings.append(
                f"{edits} file edit(s) were withdrawn by a rewind. If the rewind kept the code"
                " changes, reconstruction will differ."
            )
        steppable = ("user.message", "assistant.message", "tool.execution_start")
        return sum(e.kind in steppable for e in withdrawn)

    def _steps_for(
        self, event: _Event, parsed: _Parse, tracker: DriftTracker, cwd: str | None, start: int
    ) -> list[Step]:
        obj, kind = event.obj, event.kind
        data = _data(obj)
        base: dict[str, Any] = {
            "timestamp": _ts(tracker.get(obj, "timestamp")),
            "sidechain": bool(tracker.get(obj, "agent_id")),
            "sources": [_ref(event.line)],
        }

        def one(step_kind: Any, summary: str, **extra: Any) -> list[Step]:
            return [Step(index=start, kind=step_kind, summary=summary, **base, **extra)]

        match kind:
            case "user.message" | "assistant.message" | "assistant.reasoning":
                text = tracker.get(data, "content", required=kind == "user.message")
                if not isinstance(text, str) or not text.strip():
                    return []
                step_kind = {"user.message": "user", "assistant.message": "assistant"}.get(
                    kind, "reasoning"
                )
                return one(step_kind, one_line(text))
            case "tool.execution_start":
                return [self._tool_step(start, event, parsed, tracker, cwd, base)]
            case "session.error":
                message = tracker.get(data, "message") or data.get("errorType") or "unknown"
                return one("event", one_line(f"Error: {message}"), status="error")
            case "session.truncation":
                removed = tracker.get(data, "messages_removed")
                suffix = f" ({removed} messages removed)" if removed is not None else ""
                return one("event", f"Context truncated{suffix}")
            case "session.compaction_complete":
                return one("event", "Context compacted")
            case "session.context_cleared":
                return one("event", "Context cleared")
            case "abort":
                reason = tracker.get(data, "abort_reason")
                return one("event", f"Aborted ({reason})" if reason else "Aborted")
            case "session.resume":
                return one("event", "Session resumed")
            case "session.snapshot_rewind":
                count = tracker.get(data, "rewound_events")
                return one("event", f"Rewound {count} events" if count is not None else "Rewound")
        return []

    def _tool_step(
        self,
        index: int,
        event: _Event,
        parsed: _Parse,
        tracker: DriftTracker,
        cwd: str | None,
        base: dict[str, Any],
    ) -> Step:
        data = _data(event.obj)
        name = str(tracker.get(data, "tool_name", "unknown", required=True))
        call_id = tracker.get(data, "tool_call_id")
        args = tracker.get(data, "tool_arguments")
        side: SideEffects = tracker.spec.classify_tool(name)
        complete = parsed.completes.get(call_id) if isinstance(call_id, str) else None
        result = _data(complete.obj) if complete else {}
        status: Literal["ok", "error"] | None = None
        sources = list(base["sources"])
        if complete is not None:
            success = tracker.get(result, "success")
            status = "ok" if success is True else "error"
            sources.append(_ref(complete.line))

        ops: list[_Op] = []
        if side == "files":
            if status == "error":
                side = "none"  # the edit was rejected; nothing changed
            elif complete is None:
                side = "opaque"  # no result recorded: the edit may or may not have happened
                tracker.warnings.append(f"{name} call {call_id} has no recorded result.")
            else:
                ops = _file_ops(name, args, cwd, tracker)
                if not ops:
                    side = "none" if _is_view(name, args, tracker) else "opaque"

        summary = self._summary(name, args, ops, cwd)
        edited = self._edited_paths(result, tracker)  # also on partial failures
        if edited and not ops:
            if side in ("none", "unknown"):
                side = "opaque"  # a file changed that the log does not describe
            shown = ", ".join(display_path(p, cwd) for p in edited[:SHOWN_EDITS])
            more = f" +{len(edited) - SHOWN_EDITS}" if len(edited) > SHOWN_EDITS else ""
            summary = one_line(f"{summary} (changed: {shown}{more})")
        return Step(
            index=index,
            timestamp=base["timestamp"],
            ended_at=_ts(tracker.get(complete.obj, "timestamp")) if complete else None,
            kind="tool",
            tool=name,
            call_id=call_id if isinstance(call_id, str) else None,
            summary=summary,
            side_effects=side,
            effects=[_effect(op) for op in ops],
            status=status,
            sidechain=base["sidechain"],
            sources=sources,
        )

    @staticmethod
    def _summary(name: str, args: Any, ops: list[_Op], cwd: str | None) -> str:
        if name == "apply_patch" and ops:
            return one_line(", ".join(display_path(op.path, cwd) for op in ops))
        if isinstance(args, str):
            return one_line(args)
        return summarize_input(args if args is not None else {}, INPUT_SUMMARY_KEYS)

    @staticmethod
    def _edited_paths(result: dict[str, Any], tracker: DriftTracker) -> list[str]:
        edits = tracker.get(result, "file_edits")
        if not isinstance(edits, list):
            return []
        return [e["path"] for e in edits if isinstance(e, dict) and isinstance(e.get("path"), str)]

    def changes(self, run: Run) -> list[Change]:
        path = Path(run.source_path)
        tracker = DriftTracker(load_spec(SPEC))
        out: list[Change] = []
        for step in run.steps:
            if not step.effects:
                continue
            call = read_line(path, step.sources[0].offset, step.sources[0].length)
            args = tracker.get(_data(call or {}), "tool_arguments")
            for op in _file_ops(step.tool or "", args, run.cwd, tracker):
                out.append(
                    Change(
                        step.index,
                        op.path,
                        op.op,
                        move_to=op.move_to,
                        hunks=op.hunks,
                        replacements=op.replacements,
                        chunks=op.chunks,
                        logged_lf=op.logged_lf,
                        after=op.after,
                        unreadable=op.unreadable,
                    )
                )
        return out

    def truths(self, run: Run) -> list[Truth]:
        return []

    def detail(self, run: Run, step: Step) -> StepDetail:
        path = Path(run.source_path)
        raw = [obj for ref in step.sources if (obj := read_line(path, ref.offset, ref.length))]
        detail = StepDetail(step=step, raw=truncate_strings(raw))
        if not raw:
            return detail
        tracker = DriftTracker(load_spec(SPEC))
        data = _data(raw[0])
        if step.kind != "tool":
            detail.input = tracker.get(data, "content") or tracker.get(data, "message")
            return detail
        args = tracker.get(data, "tool_arguments")
        detail.input = args
        if len(raw) < 2:
            return detail
        result = _data(raw[1])
        text = tracker.get(result, "result_content")
        error = tracker.get(result, "error_message")
        detail.result = "\n".join(t for t in (text, error) if isinstance(t, str) and t) or None
        if step.effects:
            shown = tracker.get(result, "result_detail")
            use_shown = (
                len(step.effects) == 1
                and isinstance(shown, str)
                and _DIFF_START.search(shown) is not None
            )
            for op in _file_ops(step.tool or "", args, run.cwd, tracker):
                diff = shown if use_shown else _op_diff(op, run.cwd)
                detail.diffs.append(FileDiff(path=op.path, op=op.op, diff=str(diff)))
        return detail


def _is_view(name: str, args: Any, tracker: DriftTracker) -> bool:
    return name == "str_replace_editor" and tracker.get(args, "edit_command") == "view"


def _effect(op: _Op) -> FileEffect:
    return FileEffect(
        path=op.path,
        op=op.op,
        move_to=op.move_to,
        added=op.added,
        removed=op.removed,
        after_known=op.after is not None,
    )


def _file_ops(name: str, args: Any, cwd: str | None, tracker: DriftTracker) -> list[_Op]:
    """The file changes a successful edit-tool call made, from its arguments alone."""
    if name == "apply_patch":
        return _patch_ops(args, cwd) if isinstance(args, str) else []
    if not isinstance(args, dict):
        return []
    command = "str_replace" if name == "edit" else name
    if name == "create":
        command = "create"
    elif name == "str_replace_editor":
        command = str(tracker.get(args, "edit_command"))
    path = tracker.get(args, "edit_path")
    if command == "view":
        return []
    if not isinstance(path, str):
        tracker.missing["edit_path"] += 1
        return []
    path = _absolute(path, cwd)
    old, new = tracker.get(args, "edit_old"), tracker.get(args, "edit_new")
    text = tracker.get(args, "edit_text")
    match command:
        case "create":
            if not isinstance(text, str):
                return [_Op(path, "add", unreadable="file_text is missing")]
            return [_Op(path, "add", after=text, added=count_lines(text))]
        case "str_replace":
            if not isinstance(old, str) or not isinstance(new, str):
                return [_Op(path, "update", unreadable="old_str or new_str is missing")]
            added, removed = _counts(old.splitlines(), new.splitlines())
            return [
                _Op(
                    path,
                    "update",
                    replacements=[Replacement(old, new)],
                    added=added,
                    removed=removed,
                )
            ]
        case "insert":
            line = tracker.get(args, "edit_insert_line")
            if not isinstance(new, str) or not isinstance(line, int):
                return [_Op(path, "update", unreadable="insert_line or new_str is missing")]
            lines = tuple(new.removesuffix("\n").split("\n"))
            return [_Op(path, "update", hunks=[Hunk(max(line, 0), (), lines)], added=len(lines))]
        case "undo_edit":
            return [_Op(path, "update", unreadable="undo_edit is not logged as text")]
    return []


@dataclass
class _PatchFile:
    kind: Literal["add", "update", "delete"]
    path: str
    move_to: str | None = None
    added: list[str] = field(default_factory=list)
    """Lines of an added file."""
    chunks: list["_Chunk"] = field(default_factory=list)


@dataclass
class _Chunk:
    context: str | None
    old: list[str] = field(default_factory=list)
    new: list[str] = field(default_factory=list)
    end_of_file: bool = False
    added: int = 0
    removed: int = 0

    def chunk(self) -> PatchChunk:
        return PatchChunk(self.context, tuple(self.old), tuple(self.new), self.end_of_file)


def _parse_patch(text: str) -> list[_PatchFile]:
    """The `*** Begin Patch` format (Codex's apply_patch): Add/Delete/Update File sections.

    An update is a list of `@@ <anchor line>` chunks of ` ` context, `-` removed and `+` added
    lines; the first chunk may omit its `@@`, an empty line is an empty context line, and
    `*** End of File` pins a chunk to the end of the file.
    """
    files: list[_PatchFile] = []
    current: _PatchFile | None = None
    chunk: _Chunk | None = None
    for line in text.replace("\r\n", "\n").split("\n"):
        if line.startswith("*** End Patch"):
            break
        if line.startswith("*** Begin Patch"):
            continue
        if line.startswith("*** Add File: "):
            current = _PatchFile("add", line[14:].strip())
        elif line.startswith("*** Delete File: "):
            current = _PatchFile("delete", line[17:].strip())
        elif line.startswith("*** Update File: "):
            current = _PatchFile("update", line[17:].strip())
        elif line.startswith("*** Move to: ") and current is not None:
            current.move_to = line[13:].strip()
            continue
        elif current is None:
            continue
        elif line.startswith("*** End of File"):
            if chunk is not None:
                chunk.end_of_file = True
            continue
        elif current.kind == "add":
            if line.startswith("+"):
                current.added.append(line[1:])
            continue
        elif current.kind == "update":
            if line == "@@" or line.startswith("@@ "):
                chunk = _Chunk(line[3:] if line != "@@" else None)
                current.chunks.append(chunk)
            elif line[:1] in (" ", "+", "-", ""):
                if chunk is None:
                    if not line:
                        continue  # blank lines before the first chunk separate nothing
                    chunk = _Chunk(None)
                    current.chunks.append(chunk)
                tag, body = line[:1], line[1:]
                if tag in (" ", ""):
                    chunk.old.append(body)
                    chunk.new.append(body)
                elif tag == "-":
                    chunk.old.append(body)
                    chunk.removed += 1
                else:
                    chunk.new.append(body)
                    chunk.added += 1
            continue
        else:
            continue
        chunk = None
        files.append(current)
    return files


def _patch_ops(text: str, cwd: str | None) -> list[_Op]:
    ops: list[_Op] = []
    for file in _parse_patch(text):
        path = _absolute(file.path, cwd)
        if file.kind == "add":
            content = "".join(f"{line}\n" for line in file.added)
            ops.append(_Op(path, "add", after=content, added=len(file.added)))
        elif file.kind == "delete":
            ops.append(_Op(path, "delete"))
        else:
            move_to = _absolute(file.move_to, cwd) if file.move_to else None
            ops.append(
                _Op(
                    path,
                    "move" if move_to else "update",
                    move_to=move_to,
                    chunks=[c.chunk() for c in file.chunks] or None,
                    hunks=[] if not file.chunks else None,  # a pure move has nothing to apply
                    added=sum(c.added for c in file.chunks),
                    removed=sum(c.removed for c in file.chunks),
                    # The log holds the patch with LF endings, whatever the file uses.
                    logged_lf=True,
                )
            )
    return ops


def _op_diff(op: _Op, cwd: str | None) -> str:
    """A unified-diff view of an operation the log gives no ready-made diff for."""
    shown = display_path(op.path, cwd)
    if op.op == "add" and op.after is not None:
        return content_to_diff(shown, op.after, added=True)
    if op.op == "delete":
        return f"--- a/{shown.lstrip('/')}\n+++ /dev/null\n"
    pairs: list[tuple[list[str], list[str]]] = []
    if op.replacements:
        pairs = [(r.old.splitlines(), r.new.splitlines()) for r in op.replacements]
    elif op.chunks:
        pairs = [(list(c.old), list(c.new)) for c in op.chunks]
    elif op.hunks:
        pairs = [(list(h.old), list(h.new)) for h in op.hunks]
    name = shown.lstrip("/")
    target = display_path(op.move_to, cwd).lstrip("/") if op.move_to else name
    out = [f"--- a/{name}", f"+++ b/{target}"]
    for old, new in pairs:
        # Line numbers are relative to the replaced text: the log does not say where it was.
        out.extend(_unified(old, new)[2:])
    return "\n".join(out) + "\n"


def _unified(old: list[str], new: list[str]) -> list[str]:
    return list(difflib.unified_diff(old, new, lineterm="", n=1))


def _counts(old: list[str], new: list[str]) -> tuple[int, int]:
    """Lines added and removed going from `old` to `new`."""
    return count_diff_lines("\n".join(_unified(old, new)))
