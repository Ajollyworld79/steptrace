"""Gemini CLI adapter: ~/.gemini/tmp/<project>/chats/session-<time>-<id8>.jsonl.

The first line is the session's metadata (`sessionId`, `projectHash`, `startTime`, ...). Every
later line is one of:

- a message record (`id`, `type` user|gemini|info|error|warning, `content`; gemini messages
  carry `toolCalls`, `thoughts`, `model`, `tokens`). A message written again under the same id
  replaces the earlier record in place (tool calls are re-recorded as they finish);
- `{"$set": {...}}`, a metadata update; a `messages` list in it replaces the whole history;
- `{"$patch": {...}}`, changes to messages: `content` / tool call `result` updates (alone or in
  `updates`), `removeIds`, and `orderIds` (moves messages to the end in that order);
- `{"$rewindTo": id}`, which drops that message and everything after it.

Replaying the lines in order gives the active history, exactly as Gemini CLI resumes it.
Older versions wrote one JSON object (the whole conversation) to `session-*.json`. Subagent
sessions are `chats/<parent session id>/<session id>.jsonl` with `kind: "subagent"`; each is
its own run.

File edits (`replace`, `write_file`) log a `FileDiff` as the tool call's `resultDisplay`:
the full file content before (`originalContent`) and after (`newContent`). Shell commands are
opaque. Gemini does not log its version.
"""

import difflib
import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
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
    tail_objects,
)
from steptrace.adapters.spec import DriftTracker, load_spec
from steptrace.adapters.text import (
    content_to_diff,
    count_diff_lines,
    count_lines,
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

SPEC = "gemini"
HEAD_LINES = 400
INPUT_SUMMARY_KEYS = (
    "command", "file_path", "dir_path", "absolute_path", "path", "pattern", "query", "url",
    "title", "topic", "name", "description", "prompt", "summary",
)  # fmt: skip
OK_STATUSES = {"success"}
ERROR_STATUSES = {"error", "cancelled"}


def _ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _text(content: Any) -> str:
    """The text of a message's parts (a string, one part, or a list of parts)."""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        content = [content]
    if not isinstance(content, list):
        return ""
    return "".join(
        part
        if isinstance(part, str)
        else part["text"]
        if isinstance(part, dict) and isinstance(part.get("text"), str)
        else ""
        for part in content
    )


def _ref(line: Line) -> SourceRef:
    return SourceRef(line=line.number, offset=line.offset, length=line.length)


@dataclass
class _Msg:
    obj: dict[str, Any]
    refs: list[SourceRef]
    """The line that last wrote the message, then the patch lines that changed it."""
    seq: int = 0
    """Where the message sits in the conversation (a withdrawn message keeps its place)."""


@dataclass
class _Replay:
    meta: dict[str, Any] = field(default_factory=dict)
    messages: dict[str, _Msg] = field(default_factory=dict)
    withdrawn: dict[str, _Msg] = field(default_factory=dict)
    """Messages that left the conversation (rewind, removal, a replaced history). The files
    they changed stay changed, so their completed file edits are still steps."""
    abandoned: int = 0


@dataclass
class _Built:
    step: Step
    msg: _Msg
    tool: dict[str, Any] | None = None
    thought: dict[str, Any] | None = None


@dataclass
class _Edit:
    """A file change as the log shows it: the content before (None for a new file) and after."""

    path: str
    before: str | None
    after: str
    text: str | None
    """The tool's own unified diff, when it logged one."""
    created: bool
    own: bool
    """The tool call's `resultDisplay` is the tool's own FileDiff."""


class _Replayer:
    """Applies a log's records in order to rebuild the active history."""

    def __init__(self, tracker: DriftTracker) -> None:
        self.tracker = tracker
        self.out = _Replay()
        self.seqs: dict[str, int] = {}

    def _list(self, value: Any, name: str) -> list[Any]:
        """`value` as a list; anything else but absence is reported as drift."""
        if value is None:
            return []
        if isinstance(value, list):
            return value
        self.tracker.missing[f"{name} (not a list)"] += 1
        return []

    def run(self, path: Path) -> _Replay:
        if path.suffix == ".json":
            self._legacy(path)
            return self.out
        for line in iter_lines(path):
            obj = parse_json(line.raw)
            if obj is None:
                if line.raw.strip():
                    self.tracker.unparsable += 1
                continue
            self.record(obj, _ref(line))
        return self.out

    def _legacy(self, path: Path) -> None:
        try:
            data = json.loads(path.read_bytes())
        except ValueError:
            data = None
        if not isinstance(data, dict):
            self.tracker.unparsable += 1
            return
        self.tracker.observe("metadata", {k: v for k, v in data.items() if k != "messages"})
        self._metadata(data, SourceRef(line=0, offset=0, length=file_size(path)), replace=True)

    def record(self, obj: dict[str, Any], ref: SourceRef) -> None:
        if isinstance(obj.get("$rewindTo"), str):
            self.tracker.observe("$rewindTo", obj)
            self._rewind(obj["$rewindTo"])
        elif isinstance(obj.get("$patch"), dict):
            self.tracker.observe("$patch", obj["$patch"])
            self._patch(obj["$patch"], ref)
        elif isinstance(obj.get("id"), str):
            self._message(obj, ref)
        elif isinstance(obj.get("$set"), dict):
            self.tracker.observe("$set", obj["$set"])
            self._metadata(obj["$set"], ref, replace=True)
        elif isinstance(obj.get("sessionId"), str):
            self.tracker.observe("metadata", obj)
            self._metadata(obj, ref, replace=False)
        else:
            self.tracker.unknown_types["unrecognized"] += 1

    def _metadata(self, data: dict[str, Any], ref: SourceRef, *, replace: bool) -> None:
        """Merges metadata; a `messages` list replaces the history in `$set` and legacy files."""
        self.out.meta.update({k: v for k, v in data.items() if k != "messages"})
        messages = self.tracker.get(data, "messages")
        if not isinstance(messages, list):
            return
        incoming = [m for m in messages if isinstance(m, dict) and isinstance(m.get("id"), str)]
        if replace:
            keep = {m["id"] for m in incoming}
            for msg_id in [i for i in self.out.messages if i not in keep]:
                self._abandon(msg_id)
        for msg in incoming:
            self._message(msg, ref)

    def _message(self, msg: dict[str, Any], ref: SourceRef) -> None:
        self.tracker.observe(str(msg.get("type")), msg)
        msg_id = msg["id"]
        self.out.withdrawn.pop(msg_id, None)
        if msg_id not in self.seqs:
            self.seqs[msg_id] = len(self.seqs)
        self.out.messages[msg_id] = _Msg(msg, [ref], self.seqs[msg_id])

    def _patch(self, patch: dict[str, Any], ref: SourceRef) -> None:
        if isinstance(patch.get("id"), str):
            self._apply(patch, ref)
        for update in self._list(patch.get("updates"), "$patch.updates"):
            if isinstance(update, dict) and isinstance(update.get("id"), str):
                self._apply(update, ref)
        for msg_id in self._list(patch.get("removeIds"), "$patch.removeIds"):
            if isinstance(msg_id, str) and msg_id in self.out.messages:
                self._abandon(msg_id)
        order = [
            i for i in self._list(patch.get("orderIds"), "$patch.orderIds") if isinstance(i, str)
        ]
        moved = {i: self.out.messages[i] for i in order if i in self.out.messages}
        if moved:
            kept = {i: m for i, m in self.out.messages.items() if i not in moved}
            self.out.messages = {**kept, **moved}
            top = max(self.seqs.values())
            for n, (msg_id, msg) in enumerate(moved.items(), 1):
                msg.seq = self.seqs[msg_id] = top + n

    def _apply(self, patch: dict[str, Any], ref: SourceRef) -> None:
        msg = self.out.messages.get(patch["id"])
        if msg is None:
            return
        if "content" in patch:
            msg.obj["content"] = patch["content"]
        tool_calls = msg.obj.get("toolCalls")
        patches = self._list(patch.get("toolCalls"), "$patch.toolCalls")
        if isinstance(tool_calls, list):
            for tc_patch in patches:
                if not isinstance(tc_patch, dict) or "result" not in tc_patch:
                    continue
                for tc in tool_calls:
                    if isinstance(tc, dict) and tc.get("id") == tc_patch.get("id"):
                        tc["result"] = tc_patch["result"]
        msg.refs.append(ref)

    def _rewind(self, msg_id: str) -> None:
        ids = list(self.out.messages)
        for i in ids[ids.index(msg_id) :] if msg_id in ids else ids:
            self._abandon(i)

    def _abandon(self, msg_id: str) -> None:
        """Takes a message out of the active history (rewind, removal, replaced history)."""
        self.out.abandoned += 1
        self.out.withdrawn[msg_id] = self.out.messages.pop(msg_id)


class GeminiAdapter:
    agent: Agent = "gemini"
    spec_name = SPEC

    def discover(self, root: Path) -> list[Path]:
        # <project>/chats/session-*.jsonl|json, and subagents in <project>/chats/<parent>/.
        found: set[Path] = set()
        for pattern in ("*/chats/session-*", "*/chats/*/*"):
            found.update(p for p in root.glob(pattern) if p.suffix in (".jsonl", ".json"))
        return sorted(found)

    def summarize(self, path: Path) -> RunSummary | None:
        tracker = DriftTracker(load_spec(SPEC))
        meta: dict[str, Any] = {}
        prompt: str | None = None
        ended: datetime | None = None

        def absorb(data: dict[str, Any]) -> None:
            # Identity comes from the first record that has it; summary and times from the last.
            for key in ("session_id", "project_hash", "started", "kind", "directories"):
                if meta.get(key) is None:
                    meta[key] = tracker.get(data, key)
            for key in ("parent_session", "agent_name", "objective"):
                meta[key] = meta.get(key) or tracker.get(data, key)
            for key in ("summary", "updated"):
                meta[key] = tracker.get(data, key) or meta.get(key)

        def first_prompt(messages: Any) -> None:
            nonlocal prompt
            for msg in messages if isinstance(messages, list) else []:
                if prompt is None and isinstance(msg, dict) and msg.get("type") == "user":
                    text = _text(tracker.get(msg, "content")).strip()
                    prompt = one_line(text, 120) if text else None

        if path.suffix == ".json":
            try:
                data = json.loads(path.read_bytes())
            except ValueError:
                return None
            if not isinstance(data, dict):
                return None
            absorb(data)
            first_prompt(data.get("messages"))
        else:
            for obj in head_objects(path, HEAD_LINES):
                if (inner := _metadata_of(obj)) is not None:
                    absorb(inner)
                    first_prompt(inner.get("messages"))
                elif obj.get("type") == "user":
                    first_prompt([obj])
            for obj in tail_objects(path):
                if (inner := _metadata_of(obj)) is not None:
                    absorb(inner)
                ended = _ts(tracker.get(obj, "timestamp")) or ended

        session_id = meta.get("session_id")
        if not isinstance(session_id, str):
            return None
        subagent = meta.get("kind") == "subagent"
        parent = meta.get("parent_session") if subagent else None
        if subagent and parent is None and path.parent.parent.name == "chats":
            parent = path.parent.name
        title = (
            meta.get("summary")
            or prompt
            or (one_line(meta["objective"], 120) if meta.get("objective") else None)
            or meta.get("agent_name")
        )
        started = _ts(meta.get("started"))
        return RunSummary(
            id=f"gemini:{session_id}",
            agent="gemini",
            session_id=session_id,
            parent_session_id=parent if isinstance(parent, str) else None,
            thread_source="subagent" if subagent else None,
            source_path=str(path),
            size_bytes=file_size(path),
            title=title if isinstance(title, str) else None,
            cwd=self._cwd(path, meta.get("directories"), meta.get("project_hash")),
            started_at=started,
            ended_at=max(filter(None, (_ts(meta.get("updated")), ended, started)), default=None),
        )

    @staticmethod
    def _cwd(path: Path, directories: Any, project_hash: Any) -> str | None:
        """The project's directory: the subagent's own, else what the project folder records."""
        if isinstance(directories, list) and directories and isinstance(directories[0], str):
            return directories[0]
        project = next((p.parent for p in path.parents if p.name == "chats"), None)
        if project is None:
            return None
        try:
            root = (project / ".project_root").read_text(encoding="utf-8").strip()
        except OSError:
            root = ""
        if root:
            return root
        # ~/.gemini/projects.json maps project paths to folder names; older folders are
        # named after the sha256 of the path, which the session records as projectHash.
        try:
            data = json.loads((project.parent.parent / "projects.json").read_bytes())
        except (OSError, ValueError):
            return None
        projects = data.get("projects") if isinstance(data, dict) else None
        if not isinstance(projects, dict):
            return None
        for known, slug in projects.items():
            if slug == project.name or (
                isinstance(project_hash, str)
                and hashlib.sha256(known.encode()).hexdigest() == project_hash
            ):
                return str(known)
        return None

    def parse(self, path: Path) -> Run:
        summary = self.summarize(path)
        if summary is None:
            raise ValueError(f"{path} has no Gemini CLI session id")
        tracker = DriftTracker(load_spec(SPEC))
        replay = _Replayer(tracker).run(path)
        steps = [b.step for b in self._build(replay, tracker)]
        return Run(
            **summary.model_dump(),
            steps=steps,
            counts=count_steps(steps),
            diagnostics=tracker.diagnostics(None, replay.abandoned),
        )

    def _build(self, replay: _Replay, tracker: DriftTracker) -> list[_Built]:
        out: list[_Built] = []
        entries = [(m, False) for m in replay.messages.values()]
        entries += [(m, True) for m in replay.withdrawn.values()]
        entries.sort(key=lambda e: e[0].seq)
        for msg, withdrawn in entries:
            obj = msg.obj
            kind = obj.get("type")
            ts = _ts(tracker.get(obj, "timestamp"))
            text = _text(tracker.get(obj, "content")).strip()
            if withdrawn:
                if kind == "gemini":
                    self._withdrawn_edits(msg, ts, tracker, out)
            elif kind == "user" and text:
                step = Step(
                    index=len(out),
                    timestamp=ts,
                    kind="user",
                    summary=one_line(text),
                    sources=list(msg.refs),
                )
                out.append(_Built(step, msg))
            elif kind in ("info", "warning", "error") and text:
                step = Step(
                    index=len(out),
                    timestamp=ts,
                    kind="event",
                    summary=one_line(f"{kind}: {text}"),
                    status="error" if kind == "error" else None,
                    sources=list(msg.refs),
                )
                out.append(_Built(step, msg))
            elif kind == "gemini":
                self._assistant_steps(msg, ts, text, tracker, out)
        return out

    def _assistant_steps(
        self, msg: _Msg, ts: datetime | None, text: str, tracker: DriftTracker, out: list[_Built]
    ) -> None:
        obj = msg.obj
        thoughts = tracker.get(obj, "thoughts")
        for thought in thoughts if isinstance(thoughts, list) else []:
            if not isinstance(thought, dict) or not (shown := _thought_text(thought)):
                continue
            step = Step(
                index=len(out),
                timestamp=_ts(thought.get("timestamp")) or ts,
                kind="reasoning",
                summary=one_line(shown),
                sources=list(msg.refs),
            )
            out.append(_Built(step, msg, thought=thought))
        if text:
            step = Step(
                index=len(out),
                timestamp=ts,
                kind="assistant",
                summary=one_line(text),
                sources=list(msg.refs),
            )
            out.append(_Built(step, msg))
        for tc in self._tool_calls(obj, tracker):
            out.append(_Built(self._tool_step(len(out), tc, msg, ts, tracker), msg, tool=tc))

    def _withdrawn_edits(
        self, msg: _Msg, ts: datetime | None, tracker: DriftTracker, out: list[_Built]
    ) -> None:
        """A message that left the conversation still changed the files: keep its edits."""
        for tc in self._tool_calls(msg.obj, tracker):
            step = self._tool_step(len(out), tc, msg, ts, tracker)
            if step.effects:
                step.summary = one_line(f"(withdrawn from the conversation) {step.summary}")
                out.append(_Built(step, msg, tool=tc))

    def _tool_calls(self, obj: dict[str, Any], tracker: DriftTracker) -> list[dict[str, Any]]:
        calls = tracker.get(obj, "tool_calls")
        if calls is not None and not isinstance(calls, list):
            tracker.missing["toolCalls (not a list)"] += 1
            return []
        out = [tc for tc in calls or [] if isinstance(tc, dict)]
        for tc in out:
            self._check_tool_fields(tc, tracker)
        return out

    @staticmethod
    def _check_tool_fields(tc: dict[str, Any], tracker: DriftTracker) -> None:
        known = tracker.spec.known_fields.get("toolCall")
        if known is not None and (extra := tc.keys() - known):
            tracker.unknown_fields["toolCall"].update(extra)

    def _tool_step(
        self, index: int, tc: dict[str, Any], msg: _Msg, ts: datetime | None, tracker: DriftTracker
    ) -> Step:
        name = str(tracker.get(tc, "tool_name", required=True))
        call_id = tracker.get(tc, "tool_id", required=True)
        args = tracker.get(tc, "tool_args")
        raw_status = tracker.get(tc, "tool_status")
        status: Literal["ok", "error"] | None = (
            "ok" if raw_status in OK_STATUSES else "error" if raw_status in ERROR_STATUSES else None
        )
        side: SideEffects = tracker.spec.classify_tool(name)
        effects: list[FileEffect] = []
        if side == "files":
            edit = _edit_of(tc, tracker)
            if status == "error" and (edit is None or not edit.own):
                side = "none"  # the edit was rejected or failed; nothing changed
            elif status is None:
                side = "opaque"  # never finished in the log: it may or may not have happened
                tracker.warnings.append(f"{name} call {call_id} has no final result.")
            elif edit is not None:
                # Includes a cancelled call that still shows its own FileDiff: it ran.
                effects = [_effect(edit)]
            else:
                side = "opaque"
                tracker.warnings.append(
                    f"{name} call {call_id} has no file diff in its result; the change cannot"
                    " be rebuilt."
                )
        return Step(
            index=index,
            timestamp=_ts(tracker.get(tc, "timestamp")) or ts,
            kind="tool",
            tool=name,
            call_id=str(call_id) if call_id is not None else None,
            summary=summarize_input(args if args is not None else {}, INPUT_SUMMARY_KEYS),
            side_effects=side,
            effects=effects,
            status=status,
            sources=list(msg.refs),
        )

    def changes(self, run: Run) -> list[Change]:
        tracker = DriftTracker(load_spec(SPEC))
        built = self._build(_Replayer(tracker).run(Path(run.source_path)), tracker)
        out: list[Change] = []
        for step in run.steps:
            if not step.effects:
                continue
            tc = built[step.index].tool if step.index < len(built) else None
            edit = _edit_of(tc, tracker) if tc is not None else None
            for effect in step.effects:
                if edit is None:
                    out.append(
                        Change(step.index, effect.path, effect.op, unreadable="file diff missing")
                    )
                    continue
                after = edit.after
                if edit.created and _is_windows_path(edit.path):
                    after = after.replace("\n", "\r\n")  # Node writes new files with os.EOL
                out.append(
                    Change(
                        step.index,
                        effect.path,
                        effect.op,
                        before=edit.before,
                        after=after,
                        logged_lf=True,  # existing CRLF files are logged as LF, written as CRLF
                    )
                )
        return out

    def truths(self, run: Run) -> list[Truth]:
        return []

    def detail(self, run: Run, step: Step) -> StepDetail:
        tracker = DriftTracker(load_spec(SPEC))
        built = self._build(_Replayer(tracker).run(Path(run.source_path)), tracker)
        if step.index >= len(built):
            return StepDetail(step=step)
        item = built[step.index]
        detail = StepDetail(step=step)
        if item.tool is not None:
            detail.input = tracker.get(item.tool, "tool_args")
            detail.result = _result_text(item.tool, tracker)
            edit = _edit_of(item.tool, tracker)
            if edit is not None:
                for effect in step.effects:
                    detail.diffs.append(_show_diff(effect, edit, run.cwd))
            raw = {**item.msg.obj, "toolCalls": [item.tool]}
        else:
            if item.thought is not None:
                detail.input = _thought_text(item.thought)
            else:
                detail.input = _text(tracker.get(item.msg.obj, "content"))
            raw = item.msg.obj
        detail.raw = [truncate_strings(raw)]
        return detail


def _metadata_of(obj: dict[str, Any]) -> dict[str, Any] | None:
    """The metadata a record carries: a `$set` update or the session's first line."""
    update = obj.get("$set")
    if isinstance(update, dict):
        return update
    return obj if isinstance(obj.get("sessionId"), str) else None


def _thought_text(thought: dict[str, Any]) -> str:
    subject, description = thought.get("subject"), thought.get("description")
    parts = [p for p in (subject, description) if isinstance(p, str) and p.strip()]
    return ": ".join(p.strip() for p in parts)


def _is_windows_path(path: str) -> bool:
    return len(path) > 2 and path[0].isalpha() and path[1] == ":" and path[2] in "/\\"


def _edit_of(tc: dict[str, Any] | None, tracker: DriftTracker) -> _Edit | None:
    """The file change a tool call logged, if it has the path and the new content.

    That is the FileDiff in `resultDisplay`, or for a `replace` that creates a file (empty
    `old_string`) the call's own `new_string`: its `resultDisplay` is a plain message.
    """
    if tc is None:
        return None
    display = tracker.get(tc, "tool_display")
    if isinstance(display, dict):
        path, after = tracker.get(display, "diff_path"), tracker.get(display, "diff_after")
        if not isinstance(path, str) or not isinstance(after, str):
            return None
        before = tracker.get(display, "diff_before")
        created = bool(tracker.get(display, "diff_new_file")) or before is None
        text = tracker.get(display, "diff_text")
        return _Edit(
            path=path,
            # A new file logs originalContent "": there was no file, not an empty one.
            before=None if created or not isinstance(before, str) else before,
            after=after,
            text=text if isinstance(text, str) and text else None,
            created=created,
            own="isNewFile" in display,
        )
    args = tracker.get(tc, "tool_args")
    if (
        tracker.get(tc, "tool_name") == "replace"
        and tracker.get(tc, "tool_status") in OK_STATUSES
        and isinstance(args, dict)
        and args.get("old_string") == ""
        and isinstance(args.get("new_string"), str)
        and isinstance(path := tracker.get(args, "tool_path"), str)
    ):
        return _Edit(path, None, args["new_string"], None, created=True, own=False)
    return None


def _effect(edit: _Edit) -> FileEffect:
    if edit.text is not None:
        added, removed = count_diff_lines(edit.text)
    elif edit.created:
        added, removed = count_lines(edit.after), 0
    else:
        added = removed = 0
    return FileEffect(
        path=edit.path,
        op="add" if edit.created else "update",
        added=added,
        removed=removed,
        before_known=edit.before is not None,
        after_known=True,
    )


def _show_diff(effect: FileEffect, edit: _Edit, cwd: str | None) -> FileDiff:
    text = edit.text
    if text is None:
        shown = effect.path.removeprefix(cwd.rstrip("/\\") + "/") if cwd else effect.path
        if edit.before is not None:
            text = "".join(
                difflib.unified_diff(
                    edit.before.splitlines(keepends=True),
                    edit.after.splitlines(keepends=True),
                    f"a/{shown}",
                    f"b/{shown}",
                )
            )
        else:
            text = content_to_diff(shown, edit.after, added=True)
    return FileDiff(path=effect.path, op=effect.op, diff=text)


def _result_text(tc: dict[str, Any], tracker: DriftTracker) -> str | None:
    """What the tool returned to the model (function response output or error)."""
    result = tracker.get(tc, "tool_result")
    parts = result if isinstance(result, list) else [] if result is None else [result]
    out: list[str] = []
    for part in parts:
        if isinstance(part, str):
            out.append(part)
        elif isinstance(part, dict):
            call_response = part.get("functionResponse")
            response = call_response.get("response") if isinstance(call_response, dict) else None
            if isinstance(response, dict):
                value = next(
                    (response[k] for k in ("output", "error", "content") if k in response),
                    response,
                )
                out.append(value if isinstance(value, str) else json.dumps(value))
            elif isinstance(part.get("text"), str):
                out.append(part["text"])
            else:
                out.append(f"[{next(iter(part), 'part')}]")
    text = "\n".join(out)
    if not text and isinstance(display := tracker.get(tc, "tool_display"), str):
        text = display
    return text or None
