"""Google Antigravity adapter (the `agy` CLI, the app and the IDE).

A conversation is `<data>/brain/<conversation id>/.system_generated/logs/transcript_full.jsonl`,
one JSON object per line, in order:

- USER_INPUT: the request in `<USER_REQUEST>` tags, then metadata the app added;
- PLANNER_RESPONSE: one model turn with `thinking`, `content` and `tool_calls` (name, args);
- after a turn, one entry per tool call, in the calls' order, with what it returned.

File tools log the exact old and new text (`edit_file`) or the whole new file (`write_file`),
but not the content before. Shell commands are opaque. The transcript names neither the
workspace nor the title; `<data>/conversation_summaries.db` does.
"""

import re
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from urllib.request import url2pathname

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
from steptrace.patching import Replacement

SPEC = "antigravity"
HEAD_LINES = 200
LOGS = ".system_generated/logs"
INPUT_SUMMARY_KEYS = (
    "CommandLine", "Path", "TargetFile", "AbsolutePath", "DirectoryPath", "Query", "Pattern",
    "query", "Url", "Prompt", "Action", "toolSummary",
)  # fmt: skip
WRITES = {"write_file", "write_to_file"}
TURN = "PLANNER_RESPONSE"
PROMPT = "USER_INPUT"
NOTES = {"CONVERSATION_HISTORY", "CHECKPOINT", "SYSTEM_MESSAGE", "ERROR_MESSAGE"}
"""Entries that are neither a turn nor what a tool returned."""
_REQUEST = re.compile(r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>", re.DOTALL)
_TIMES = re.compile(r"\A(?:(?:Created|Completed) At: \S+\n)+")


def _ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _prompt(content: Any) -> str:
    """What the user typed, without the metadata the app wraps it in."""
    text = content if isinstance(content, str) else ""
    found = _REQUEST.search(text)
    return (found.group(1) if found else text).strip()


def _output(entry: dict[str, Any], tracker: DriftTracker) -> str:
    content = tracker.get(entry, "content")
    return _TIMES.sub("", content) if isinstance(content, str) else ""


@dataclass
class _Entry:
    obj: dict[str, Any]
    ref: SourceRef


@dataclass
class _Built:
    step: Step
    entry: _Entry
    text: str = ""
    call: dict[str, Any] | None = None
    result: _Entry | None = None


@dataclass
class _Edit:
    path: str
    content: str | None
    """The whole new file, for a tool that writes it."""
    replacements: list[Replacement]


def _edit_of(call: dict[str, Any], tracker: DriftTracker) -> _Edit | None:
    """The change a file tool was asked to make, or None if its arguments are not understood."""
    args = tracker.get(call, "tool_args")
    path = tracker.get(args, "file_path")
    if not isinstance(path, str):
        return None
    if tracker.get(call, "tool_name") in WRITES:
        content = tracker.get(args, "file_content")
        return _Edit(path, content, []) if isinstance(content, str) else None
    several = tracker.get(args, "edits")
    replacements = []
    for edit in several if isinstance(several, list) else [args]:
        old, new = tracker.get(edit, "edit_old"), tracker.get(edit, "edit_new")
        if not isinstance(old, str) or not isinstance(new, str):
            return None
        replacements.append(Replacement(old, new, all=bool(tracker.get(edit, "edit_all"))))
    return _Edit(path, None, replacements) if replacements else None


class AntigravityAdapter:
    agent: Agent = "antigravity"
    spec_name = SPEC

    def discover(self, root: Path) -> list[Path]:
        """`root` is a `brain` folder: one folder per conversation."""
        found = {p.parent: p for p in root.glob(f"*/{LOGS}/transcript.jsonl")}
        # The full transcript keeps long texts whole.
        found.update({p.parent: p for p in root.glob(f"*/{LOGS}/transcript_full.jsonl")})
        return sorted(found.values())

    def summarize(self, path: Path) -> RunSummary | None:
        tracker = DriftTracker(load_spec(SPEC))
        prompt: str | None = None
        started: datetime | None = None
        folders: Counter[str] = Counter()
        for obj in head_objects(path, HEAD_LINES):
            started = started or _ts(tracker.get(obj, "timestamp"))
            if prompt is None and tracker.get(obj, "type") == PROMPT:
                prompt = one_line(_prompt(tracker.get(obj, "content")), 120) or None
            for call in _calls(obj, tracker):
                folder = tracker.get(tracker.get(call, "tool_args"), "command_cwd")
                if isinstance(folder, str):
                    folders[folder] += 1
        if started is None:
            return None
        ended = next(
            (t for o in reversed(tail_objects(path)) if (t := _ts(tracker.get(o, "timestamp")))),
            started,
        )
        session_id = path.parents[2].name
        title, workspace, parent = _index_entry(path.parents[3].parent, session_id)
        return RunSummary(
            id=f"{self.agent}:{session_id}",
            agent=self.agent,
            session_id=session_id,
            parent_session_id=parent,
            thread_source="subagent" if parent else None,
            source_path=str(path),
            size_bytes=file_size(path),
            title=title or prompt,
            cwd=workspace or (folders.most_common(1)[0][0] if folders else None),
            started_at=started,
            ended_at=ended,
        )

    def parse(self, path: Path) -> Run:
        summary = self.summarize(path)
        if summary is None:
            raise ValueError(f"{path} is not an Antigravity transcript")
        tracker = DriftTracker(load_spec(SPEC))
        steps = [b.step for b in self._build(path, tracker)]
        return Run(
            **summary.model_dump(),
            steps=steps,
            counts=count_steps(steps),
            diagnostics=tracker.diagnostics(None),
        )

    def _build(self, path: Path, tracker: DriftTracker) -> list[_Built]:
        entries: list[_Entry] = []
        for line in iter_lines(path):
            obj = parse_json(line.raw)
            if obj is not None:
                tracker.observe(str(tracker.get(obj, "type", required=True)), obj)
                entries.append(_Entry(obj, _ref(line)))
            elif line.raw.strip():
                tracker.unparsable += 1

        out: list[_Built] = []

        def add(entry: _Entry, kind: Literal["user", "assistant", "reasoning"], text: str) -> None:
            step = Step(
                index=len(out),
                timestamp=_ts(tracker.get(entry.obj, "timestamp")),
                kind=kind,
                summary=one_line(text),
                sources=[entry.ref],
            )
            out.append(_Built(step, entry, text=text))

        for i, entry in enumerate(entries):
            kind = tracker.get(entry.obj, "type")
            if kind == PROMPT and (text := _prompt(tracker.get(entry.obj, "content"))):
                add(entry, "user", text)
            elif kind == TURN:
                for part, key in (("reasoning", "thinking"), ("assistant", "content")):
                    text = tracker.get(entry.obj, key)
                    if isinstance(text, str) and text.strip():
                        add(entry, part, text.strip())  # type: ignore[arg-type]
                calls = _calls(entry.obj, tracker)
                for call, result in zip(calls, _results(entries, i, len(calls)), strict=True):
                    step = self._tool_step(len(out), entry, call, result, tracker)
                    out.append(_Built(step, entry, call=call, result=result))
        return out

    def _tool_step(
        self,
        index: int,
        entry: _Entry,
        call: dict[str, Any],
        result: _Entry | None,
        tracker: DriftTracker,
    ) -> Step:
        name = str(tracker.get(call, "tool_name", required=True))
        args = tracker.get(call, "tool_args")
        side: SideEffects = tracker.spec.classify_tool(name)
        outcome = tracker.get(result.obj, "status") if result else None
        exit_code = tracker.get(result.obj, "exit_code") if result else None
        status: Literal["ok", "error"] | None = None
        if outcome in ("ERROR", "CANCELED") or exit_code not in (None, 0):
            status = "error"
        elif outcome == "DONE":
            status = "ok"
        effects: list[FileEffect] = []
        if side == "files":
            edit = _edit_of(call, tracker)
            if outcome == "ERROR":
                side = "none"  # refused or not applicable; nothing changed
            elif status != "ok" or edit is None:
                side = "opaque"
                why = "has no final result" if edit else "has arguments steptrace does not know"
                tracker.warnings.append(f"{name} call at step {index} {why}.")
            else:
                effects = [_effect(edit)]
        return Step(
            index=index,
            timestamp=_ts(tracker.get((result or entry).obj, "timestamp")),
            kind="tool",
            tool=name,
            summary=summarize_input(args if args is not None else {}, INPUT_SUMMARY_KEYS),
            side_effects=side,
            effects=effects,
            status=status,
            sources=[entry.ref, *([result.ref] if result else [])],
        )

    def changes(self, run: Run) -> list[Change]:
        tracker = DriftTracker(load_spec(SPEC))
        built = self._build(Path(run.source_path), tracker)
        out: list[Change] = []
        for step in run.steps:
            if not step.effects:
                continue
            call = built[step.index].call if step.index < len(built) else None
            edit = _edit_of(call, tracker) if call is not None else None
            for effect in step.effects:
                if edit is None:
                    missing = "the edit is no longer in the log"
                    out.append(Change(step.index, effect.path, effect.op, unreadable=missing))
                elif edit.content is not None:
                    out.append(Change(step.index, effect.path, effect.op, after=edit.content))
                else:
                    out.append(
                        Change(step.index, effect.path, effect.op, replacements=edit.replacements)
                    )
        return out

    def truths(self, run: Run) -> list[Truth]:
        return []

    def detail(self, run: Run, step: Step) -> StepDetail:
        tracker = DriftTracker(load_spec(SPEC))
        built = self._build(Path(run.source_path), tracker)
        if step.index >= len(built):
            return StepDetail(step=step)
        item = built[step.index]
        detail = StepDetail(step=step, input=item.text or None)
        raw = [item.entry.obj]
        if item.call is not None:
            detail.input = tracker.get(item.call, "tool_args")
            raw = [{**item.entry.obj, "tool_calls": [item.call]}]
            if item.result is not None:
                detail.result = _output(item.result.obj, tracker) or None
                raw.append(item.result.obj)
            edit = _edit_of(item.call, tracker) if step.effects else None
            if edit is not None:
                shown = display_path(edit.path, run.cwd)
                detail.diffs = [
                    FileDiff(path=e.path, op=e.op, diff=_diff(edit, shown)) for e in step.effects
                ]
        detail.raw = [truncate_strings(obj) for obj in raw]
        return detail


def _ref(line: Line) -> SourceRef:
    return SourceRef(line=line.number, offset=line.offset, length=line.length)


def _calls(obj: dict[str, Any], tracker: DriftTracker) -> list[dict[str, Any]]:
    calls = tracker.get(obj, "tool_calls")
    return [c for c in calls if isinstance(c, dict)] if isinstance(calls, list) else []


def _results(entries: list[_Entry], turn: int, calls: int) -> list[_Entry | None]:
    """What each call of a turn returned. Results name no call, only their order tells; when
    their number differs (a background task, a cancelled turn) no call gets one."""
    found: list[_Entry | None] = []
    for entry in entries[turn + 1 :]:
        kind = entry.obj.get("type")
        if kind in (TURN, PROMPT):
            break
        if kind not in NOTES:
            found.append(entry)
    return found if len(found) == calls else [None] * calls


def _effect(edit: _Edit) -> FileEffect:
    if edit.content is not None:
        added, removed = count_lines(edit.content), 0
    else:
        added = sum(count_lines(r.new) for r in edit.replacements)
        removed = sum(count_lines(r.old) for r in edit.replacements)
    return FileEffect(
        path=edit.path,
        # The log does not say whether a written file existed.
        op="add" if edit.content is not None else "update",
        added=added,
        removed=removed,
        before_known=False,
        after_known=edit.content is not None,
    )


def _diff(edit: _Edit, shown: str) -> str:
    if edit.content is not None:
        return content_to_diff(shown, edit.content, added=True)
    # The log has no line numbers, only the texts.
    parts = [f"--- a/{shown}", f"+++ b/{shown}"]
    for r in edit.replacements:
        parts.append("@@ @@")
        parts += [f"-{line}" for line in r.old.splitlines()]
        parts += [f"+{line}" for line in r.new.splitlines()]
    return "\n".join(parts) + "\n"


def _index_entry(data: Path, session_id: str) -> tuple[str | None, str | None, str | None]:
    """Title, workspace folder and parent conversation from Antigravity's own index."""
    index = data / "conversation_summaries.db"
    # A leftover -wal needs normal read-only access; without one, SQLite cannot open a database
    # in WAL mode read-only unless told that nobody is writing.
    wal = index.with_name(index.name + "-wal").exists()
    uri = f"{index.absolute().as_uri()}?mode=ro{'' if wal else '&immutable=1'}"
    try:
        connection = sqlite3.connect(uri, uri=True)
        try:
            row = connection.execute(
                "SELECT title, workspace_uris, parent_conversation_id"
                " FROM conversation_summaries WHERE conversation_id = ?",
                (session_id,),
            ).fetchone()
        finally:
            connection.close()
    except sqlite3.Error:  # absent, busy or another schema: the transcript still works
        return None, None, None
    if row is None:
        return None, None, None
    title, uris, parent = row
    folders = parse_json(f'{{"uris": {uris or "[]"}}}'.encode()) or {}
    first = next((u for u in folders.get("uris") or [] if str(u).startswith("file:")), None)
    folder = url2pathname(urlsplit(first).path) if first else None
    return title or None, folder, parent or None
