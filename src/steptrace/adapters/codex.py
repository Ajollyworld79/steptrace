"""Codex adapter: ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl.

Tool calls come from `response_item` lines (what the model asked for). File changes come
from `event_msg` `item_completed` items of type FileChange, which Codex writes for every
patch, including patches applied from inside `exec` code. Each FileChange becomes its own
step, pointing at the tool call that was open when it completed, so the order of file
changes is exact even when calls run in parallel.
"""

import json
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any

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
from steptrace.patching import PatchError, hunks_from_unified

SPEC = "codex"
HEAD_LINES = 200
CALL_TYPES = ("custom_tool_call", "function_call")
OUTPUT_TYPES = ("custom_tool_call_output", "function_call_output")
ARG_SUMMARY_KEYS = ("cmd", "command", "code", "title", "query", "path", "url")
SKIPPED_ITEMS = {"McpToolCall", "CommandExecution", "WebSearch", "ImageView", "ContextCompaction"}
"""Items that duplicate a response_item tool call (or the `compacted` line)."""


def _ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _entry_type(obj: dict[str, Any]) -> str:
    kind = str(obj.get("type"))
    payload = obj.get("payload")
    if not isinstance(payload, dict) or kind in ("session_meta", "turn_context", "world_state"):
        return kind
    if kind == "compacted":
        return kind
    sub = payload.get("type")
    if sub is None:
        return kind
    if kind == "event_msg" and sub == "item_completed":
        item = payload.get("item")
        return f"item:{item.get('type') if isinstance(item, dict) else None}"
    return f"{kind}:{sub}"


def _ref(line: Line) -> SourceRef:
    return SourceRef(line=line.number, offset=line.offset, length=line.length)


def _item_text(item: dict[str, Any]) -> str:
    content = item.get("content")
    if isinstance(content, list):
        return "\n".join(
            str(c.get("text", "")) for c in content if isinstance(c, dict) and c.get("text")
        )
    return ""


def _thread_names(index_path: Path) -> dict[str, str]:
    try:
        mtime = index_path.stat().st_mtime_ns
    except OSError:
        return {}
    return _load_thread_names(index_path, mtime)


@cache
def _load_thread_names(index_path: Path, mtime_ns: int) -> dict[str, str]:
    """Codex's thread titles; keyed on mtime so a long-running UI sees renames."""
    names: dict[str, str] = {}
    try:
        lines = index_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return names
    for raw in lines:
        obj = parse_json(raw.encode())
        if obj and isinstance(obj.get("id"), str) and isinstance(obj.get("thread_name"), str):
            names[obj["id"]] = obj["thread_name"]
    return names


class CodexAdapter:
    agent: Agent = "codex"
    spec_name = SPEC

    def discover(self, root: Path) -> list[Path]:
        return sorted(root.glob("**/*.jsonl"))

    def summarize(self, path: Path) -> RunSummary | None:
        tracker = DriftTracker(load_spec(SPEC))
        meta: dict[str, Any] | None = None
        title: str | None = None
        for obj in head_objects(path, HEAD_LINES):
            if meta is None and obj.get("type") == "session_meta":
                meta = obj
            if title is None and _entry_type(obj) == "item:UserMessage":
                item = tracker.get(obj, "item") or {}
                text = _item_text(item).strip()
                title = one_line(text, 120) if text else None
            if meta is not None and title is not None:
                break
        if meta is None:
            return None
        session_id = tracker.get(meta, "session_id")
        if not isinstance(session_id, str):
            return None
        ended = None
        for obj in tail_objects(path):
            ended = _ts(tracker.get(obj, "timestamp")) or ended
        named = _thread_names(self._index_path(path)).get(session_id)
        started = _ts(tracker.get(meta, "started"))
        source = tracker.get(meta, "thread_source")
        return RunSummary(
            id=f"codex:{session_id}",
            agent="codex",
            session_id=session_id,
            source_path=str(path),
            size_bytes=file_size(path),
            title=named or title,
            cwd=tracker.get(meta, "cwd"),
            started_at=started,
            ended_at=ended or started,
            version=tracker.get(meta, "version"),
            git_branch=tracker.get(meta, "git_branch"),
            git_commit=tracker.get(meta, "git_commit"),
            parent_session_id=tracker.get(meta, "parent_session"),
            thread_source=source if source != "user" else None,
        )

    @staticmethod
    def _index_path(path: Path) -> Path:
        # ~/.codex/sessions/YYYY/MM/DD/<file> or ~/.codex/archived_sessions/<file>
        # -> ~/.codex/session_index.jsonl
        for parent in path.parents:
            if parent.name in ("sessions", "archived_sessions"):
                return parent.parent / "session_index.jsonl"
        return path.parent / "session_index.jsonl"

    def parse(self, path: Path) -> Run:
        spec = load_spec(SPEC)
        tracker = DriftTracker(spec)
        summary = self.summarize(path)
        if summary is None:
            raise ValueError(f"{path} has no Codex session_meta")

        steps: list[Step] = []
        open_calls: dict[str, int] = {}  # call_id -> step index, in opening order
        children: dict[int, int] = {}
        parallel_changes = 0

        for line in iter_lines(path):
            obj = parse_json(line.raw)
            if obj is None:
                if line.raw.strip():
                    tracker.unparsable += 1
                continue
            kind = _entry_type(obj)
            raw_payload = (
                tracker.get(obj, "item") if kind.startswith("item:") else obj.get("payload")
            )
            payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
            if not tracker.observe(kind, payload):
                continue
            ts = _ts(tracker.get(obj, "timestamp"))
            index = len(steps)
            base: dict[str, Any] = {"index": index, "timestamp": ts, "sources": [_ref(line)]}

            match kind.split(":", 1):
                case ["response_item", sub] if sub in CALL_TYPES:
                    steps.append(self._call_step(payload, tracker, base))
                    if steps[-1].call_id:
                        open_calls[steps[-1].call_id] = index
                case ["response_item", sub] if sub in OUTPUT_TYPES:
                    call_index = open_calls.pop(str(tracker.get(payload, "call_id")), None)
                    if call_index is not None:
                        call = steps[call_index]
                        call.sources.append(_ref(line))
                        call.ended_at = ts
                        output = self._output_text(payload.get("output"))
                        rejected = output.startswith(spec.error_prefixes)
                        failed = rejected or spec.command_failed(output)
                        call.status = "error" if failed else "ok"
                        if rejected and call.side_effects == "files":
                            call.side_effects = "none"  # the patch was rejected
                case ["item", "UserMessage"]:
                    if text := _item_text(payload).strip():
                        steps.append(Step(kind="user", summary=one_line(text), **base))
                case ["item", "AgentMessage"]:
                    if text := _item_text(payload).strip():
                        steps.append(Step(kind="assistant", summary=one_line(text), **base))
                case ["item", "Reasoning"]:
                    parts = payload.get("summary_text") or []
                    if text := "\n".join(str(p) for p in parts).strip():
                        steps.append(Step(kind="reasoning", summary=one_line(text), **base))
                case ["item", "Plan"]:
                    steps.append(
                        Step(
                            kind="event",
                            summary=one_line(f"Plan: {payload.get('text', '')}"),
                            **base,
                        )
                    )
                case ["item", "FileChange"]:
                    parent = next(reversed(open_calls.values()), None)
                    parallel_changes += len(open_calls) > 1
                    if parent is not None:
                        children[parent] = children.get(parent, 0) + 1
                    steps.append(self._file_change_step(payload, tracker, base, parent))
                case ["compacted"]:
                    steps.append(Step(kind="event", summary="Context compacted", **base))
                case ["event_msg", "turn_aborted"]:
                    steps.append(Step(kind="event", summary="Turn aborted", status="error", **base))
                case ["item", other] if other not in SKIPPED_ITEMS:
                    steps.append(Step(kind="event", summary=other, **base))
                case _:
                    pass

        for step in steps:
            if step.kind == "tool" and step.side_effects == "files":
                if children.get(step.index):
                    step.side_effects = "none"  # its changes are the child file_change steps
                else:
                    step.side_effects = "opaque"
                    tracker.warnings.append(
                        f"{step.tool} call {step.call_id} has no FileChange record; its changes"
                        " are unknown."
                    )
        if parallel_changes:
            tracker.warnings.append(
                f"{parallel_changes} file change(s) completed while several tool calls were open;"
                " they are attached to the most recent one."
            )
        return Run(
            **summary.model_dump(),
            steps=steps,
            counts=count_steps(steps),
            diagnostics=tracker.diagnostics(summary.version),
        )

    def _call_step(
        self, payload: dict[str, Any], tracker: DriftTracker, base: dict[str, Any]
    ) -> Step:
        name = str(payload.get("name"))
        call_id = tracker.get(payload, "call_id")
        if payload.get("type") == "custom_tool_call":
            raw_input: Any = payload.get("input", "")
            summary = self._custom_summary(name, str(raw_input))
        else:
            try:
                raw_input = json.loads(payload.get("arguments") or "{}")
            except ValueError:
                raw_input = payload.get("arguments")
            summary = summarize_input(raw_input, ARG_SUMMARY_KEYS)
        side: SideEffects = tracker.spec.classify_tool(name)
        return Step(
            kind="tool",
            tool=name,
            call_id=call_id if isinstance(call_id, str) else None,
            summary=summary,
            side_effects=side,
            **base,
        )

    @staticmethod
    def _custom_summary(name: str, text: str) -> str:
        if name == "apply_patch":
            files = [
                ln.split(":", 1)[1].strip()
                for ln in text.splitlines()
                if ln.startswith(("*** Update File:", "*** Add File:", "*** Delete File:"))
            ]
            if files:
                return one_line(", ".join(files))
        return one_line(text)

    def _file_change_step(
        self,
        payload: dict[str, Any],
        tracker: DriftTracker,
        base: dict[str, Any],
        parent: int | None,
    ) -> Step:
        changes = tracker.get(payload, "changes", required=True) or {}
        effects: list[FileEffect] = []
        for path, change in changes.items() if isinstance(changes, dict) else []:
            effects.append(self._effect(path, change if isinstance(change, dict) else {}, tracker))
        ok = payload.get("status") in (None, "completed")
        names = ", ".join(e.path for e in effects)
        return Step(
            ended_at=base["timestamp"],
            kind="file_change",
            summary=one_line(names),
            side_effects="files" if ok else "none",
            effects=effects if ok else [],
            status="ok" if ok else "error",
            parent=parent,
            **base,
        )

    @staticmethod
    def _effect(path: str, change: dict[str, Any], tracker: DriftTracker) -> FileEffect:
        kind = tracker.get(change, "change_kind")
        content = tracker.get(change, "change_content")
        match kind:
            case "add":
                text = content if isinstance(content, str) else ""
                return FileEffect(
                    path=path,
                    op="add",
                    added=count_lines(text),
                    after_known=isinstance(content, str),
                )
            case "delete":
                text = content if isinstance(content, str) else ""
                return FileEffect(
                    path=path,
                    op="delete",
                    removed=count_lines(text),
                    before_known=isinstance(content, str),
                )
            case _:
                if kind != "update":
                    tracker.warnings.append(f"Unknown file change type {kind!r} for {path}.")
                diff = tracker.get(change, "change_diff") or ""
                added, removed = count_diff_lines(diff)
                move_to = tracker.get(change, "change_move")
                return FileEffect(
                    path=path,
                    op="move" if move_to else "update",
                    move_to=move_to,
                    added=added,
                    removed=removed,
                )

    def changes(self, run: Run) -> list[Change]:
        path = Path(run.source_path)
        tracker = DriftTracker(load_spec(SPEC))
        out: list[Change] = []
        for step in run.steps:
            if step.kind != "file_change" or not step.effects:
                continue
            obj = read_line(path, step.sources[0].offset, step.sources[0].length)
            item = tracker.get(obj, "item") if obj else None
            changes = tracker.get(item, "changes") if isinstance(item, dict) else None
            changes = changes if isinstance(changes, dict) else {}
            for effect in step.effects:
                change = changes.get(effect.path)
                out.append(self._change(step.index, effect, change, tracker))
        return out

    @staticmethod
    def _change(index: int, effect: FileEffect, change: Any, tracker: DriftTracker) -> Change:
        if not isinstance(change, dict):
            return Change(index, effect.path, effect.op, unreadable="FileChange entry missing")
        content = tracker.get(change, "change_content")
        content = content if isinstance(content, str) else None
        match effect.op:
            case "add":
                if content is None:
                    return Change(index, effect.path, "add", unreadable="added file has no content")
                return Change(index, effect.path, "add", after=content)
            case "delete":
                return Change(index, effect.path, "delete", before=content)
            case _:
                diff = tracker.get(change, "change_diff") or ""
                try:
                    hunks = hunks_from_unified(str(diff))
                except PatchError as exc:
                    return Change(index, effect.path, effect.op, unreadable=str(exc))
                return Change(index, effect.path, effect.op, move_to=effect.move_to, hunks=hunks)

    def truths(self, run: Run) -> list[Truth]:
        return []  # Codex keeps no separate file snapshots

    def detail(self, run: Run, step: Step) -> StepDetail:
        path = Path(run.source_path)
        raw = [obj for ref in step.sources if (obj := read_line(path, ref.offset, ref.length))]
        detail = StepDetail(step=step, raw=truncate_strings(raw))
        if not raw:
            return detail
        tracker = DriftTracker(load_spec(SPEC))
        payload = raw[0].get("payload") or {}
        match step.kind:
            case "tool":
                if payload.get("type") == "custom_tool_call":
                    detail.input = payload.get("input")
                else:
                    try:
                        detail.input = json.loads(payload.get("arguments") or "{}")
                    except ValueError:
                        detail.input = payload.get("arguments")
                if len(raw) > 1:
                    detail.result = self._output_text((raw[1].get("payload") or {}).get("output"))
            case "user" | "assistant":
                detail.input = _item_text(tracker.get(raw[0], "item") or {})
            case "reasoning":
                item = tracker.get(raw[0], "item") or {}
                detail.input = "\n".join(str(p) for p in item.get("summary_text") or [])
            case "file_change":
                item = tracker.get(raw[0], "item") or {}
                changes = item.get("changes") or {}
                for effect in step.effects:
                    change = changes.get(effect.path) or {}
                    detail.diffs.append(self._diff(effect, change, run.cwd))
        return detail

    @staticmethod
    def _output_text(output: Any) -> str:
        if isinstance(output, str):
            return output
        if isinstance(output, list):
            return "\n".join(
                str(o.get("text", "")) if isinstance(o, dict) else str(o) for o in output
            )
        return json.dumps(output)

    @staticmethod
    def _diff(effect: FileEffect, change: dict[str, Any], cwd: str | None) -> FileDiff:
        content = change.get("content")
        shown = display_path(effect.path, cwd)
        if effect.op == "add" and isinstance(content, str):
            text = content_to_diff(shown, content, added=True)
        elif effect.op == "delete" and isinstance(content, str):
            text = content_to_diff(shown, content, added=False)
        else:
            body = str(change.get("unified_diff") or "")
            rel = shown.lstrip("/")
            target = display_path(effect.move_to or effect.path, cwd).lstrip("/")
            text = f"--- a/{rel}\n+++ b/{target}\n{body}" if body else ""
        return FileDiff(path=effect.path, op=effect.op, diff=text)
