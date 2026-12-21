"""omp (oh-my-pi) adapter: ~/.omp/agent/sessions/<project>/<time>_<session>.jsonl.

Entries form a tree through `parentId`; the active history is the chain from the last entry
back to the root, as in Claude Code. Tool calls are `toolCall` blocks in assistant messages,
joined to their `toolResult` messages by `toolCallId`.

An edit logs a line-numbered diff (`details.diff`: ` N|` context and `-N|` removed lines
carry old line numbers, `+N|` added lines new ones), usually with the whole file before and
after (`oldText`/`newText`; omp prunes these in long sessions). A write logs the content it
wrote. Shell builtins that change files report them in the command's `details.changes`.

Subagents (`task`) log their own sessions next to the parent: <session>/<Name>.jsonl, with
their own subagents under <session>/<Name>/. Their file changes are merged into the parent's
timeline by time, as file_change steps under the task call that started them, so rebuilding
the parent includes what its subagents did. Each subagent is also listed as its own run.
"""

import json
import os
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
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
    read_ref,
    tail_objects,
)
from steptrace.adapters.spec import DriftTracker, load_spec
from steptrace.adapters.text import (
    content_to_diff,
    count_lines,
    display_path,
    numbered_to_diff,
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
from steptrace.patching import LineOp, hunks_from_numbered
from steptrace.wyhash import ABSENT

SPEC = "omp"
HEAD_LINES = 400
LEDGER = "changes.jsonl"
"""omp's change ledger in a session's directory: every file change with fingerprints of the
content before and after, line edits for changes the session log lacks (shell commands), and
commits the agent made. Older ledgers hold fingerprints only."""
NOT_SESSIONS = {LEDGER}
LEDGER_SLACK = timedelta(milliseconds=100)
"""How long after a tool call's result its ledger entry may be written."""
INPUT_SUMMARY_KEYS = ("command", "path", "pattern", "query", "url", "code", "i")
_ICONS = re.compile("[\ue000-\uf8ff\U000f0000-\U0010ffff]")
"""Private-use characters: omp prefixes titles with a nerd-font icon most fonts lack."""
_ADDED = re.compile(r"^\+\d+\|", re.MULTILINE)
_REMOVED = re.compile(r"^-\d+\|", re.MULTILINE)


def _ref(line: Line) -> SourceRef:
    return SourceRef(line=line.number, offset=line.offset, length=line.length)


def _ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _text(content: Any, block_type: str = "text") -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n\n".join(
        str(b.get(block_type, ""))
        for b in content
        if isinstance(b, dict) and b.get("type") == block_type
    ).strip()


def _title(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return one_line(_ICONS.sub("", value)) or None


def _absolute(logged: Any, cwd: str | None) -> str | None:
    """A filesystem path for a logged one; None for internal URLs (local://, agent://)."""
    if not isinstance(logged, str) or not logged or "://" in logged:
        return None
    path = os.path.expanduser(logged)
    if not os.path.isabs(path):
        if not cwd:
            return None
        path = os.path.join(cwd, path)
    return os.path.normpath(path)


@dataclass(frozen=True)
class _Record:
    """One file a tool call changed, as logged."""

    path: str
    op: Literal["add", "update", "delete"]
    diff: str | None = None
    before: str | None = None
    after: str | None = None


@dataclass
class _Result:
    obj: dict[str, Any]
    line: Line
    timestamp: datetime | None


@dataclass
class _Entry:
    line: Line
    obj: dict[str, Any]
    id: str | None
    parent: str | None


@dataclass
class _Parse:
    entries: list[_Entry] = field(default_factory=list)
    results: dict[str, _Result] = field(default_factory=dict)


class OmpAdapter:
    agent: Agent = "omp"
    spec_name = SPEC

    def discover(self, root: Path) -> list[Path]:
        return sorted(p for p in root.rglob("*.jsonl") if p.name not in NOT_SESSIONS)

    def summarize(self, path: Path) -> RunSummary | None:
        if path.name in NOT_SESSIONS:
            return None
        tracker = DriftTracker(load_spec(self.spec_name))
        session_id = cwd = parent_session = continues = version = None
        started: datetime | None = None
        header_title = session_title = changed_title = first_prompt = None
        for obj in head_objects(path, HEAD_LINES):
            version = version or tracker.get(obj, "runtime_version")
            match obj.get("type"):
                case "title":
                    header_title = header_title or tracker.get(obj, "title") or None
                case "session":
                    session_id = tracker.get(obj, "id")
                    cwd = tracker.get(obj, "cwd")
                    started = _ts(tracker.get(obj, "timestamp"))
                    parent_session = tracker.get(obj, "parent_session")
                    continues = tracker.get(obj, "continuation_of")
                    session_title = tracker.get(obj, "title") or None
                case "title_change":
                    changed_title = tracker.get(obj, "title") or changed_title
                case "session_info":  # Pi: the name set with /name
                    changed_title = tracker.get(obj, "session_name") or changed_title
                case "custom" if tracker.get(obj, "custom_type") == "committed-head":
                    version = tracker.get(obj, "app_version") or version
                case "message" if first_prompt is None and tracker.get(obj, "role") == "user":
                    text = _text(tracker.get(obj, "content"))
                    first_prompt = one_line(text, 120) if text else None
        ended = None
        for obj in tail_objects(path):
            ended = _ts(tracker.get(obj, "timestamp")) or ended
            version = tracker.get(obj, "runtime_version") or version
            if obj.get("type") == "title_change":
                changed_title = tracker.get(obj, "title") or changed_title
            if obj.get("type") == "session_info":
                changed_title = tracker.get(obj, "session_name") or changed_title
            if tracker.get(obj, "custom_type") == "committed-head":
                version = tracker.get(obj, "app_version") or version
        if not isinstance(session_id, str):
            return None
        # A subagent names its parent's log; a continuation (a session carried on in a new
        # file) names the session it continues, and is a session of its own.
        is_subagent = isinstance(parent_session, str) and not continues
        parent_id = Path(str(parent_session)).stem.rsplit("_", 1)[-1] if is_subagent else None
        return RunSummary(
            id=f"{self.agent}:{session_id}",
            agent=self.agent,
            session_id=session_id,
            parent_session_id=parent_id,
            thread_source=path.stem if parent_id else None,
            source_path=str(path),
            size_bytes=file_size(path),
            # The header line is rewritten in place, so it holds the current title.
            title=_title(header_title or changed_title or session_title or first_prompt),
            cwd=cwd,
            started_at=started,
            ended_at=ended or started,
            version=str(version) if version else None,
        )

    def parse(self, path: Path) -> Run:
        tracker = DriftTracker(load_spec(self.spec_name))
        summary = self.summarize(path)
        if summary is None:
            raise ValueError(f"{path} has no {self.agent} session header")

        parsed = self._read(path, tracker)
        chain = self._active_chain(parsed.entries)
        steps: list[Step] = []
        task_calls: dict[str, list[tuple[datetime | None, int]]] = {}
        abandoned = abandoned_edits = 0
        for entry in parsed.entries:
            obj = entry.obj
            on_chain = entry.id is None or entry.id in chain
            ts = _ts(tracker.get(obj, "timestamp"))
            base: dict[str, Any] = {"timestamp": ts, "sources": [_ref(entry.line)]}
            if obj.get("type") == "branch_summary":
                text = tracker.get(obj, "summary")
                if on_chain and isinstance(text, str) and text.strip():
                    steps.append(
                        Step(
                            index=len(steps),
                            kind="event",
                            summary=one_line(f"Branch summary: {text}"),
                            **base,
                        )
                    )
                continue
            if obj.get("type") == "compaction":
                if on_chain:
                    steps.append(
                        Step(index=len(steps), kind="event", summary="Context compacted", **base)
                    )
                continue
            if obj.get("type") != "message":
                continue
            role = tracker.get(obj, "role")
            content = tracker.get(obj, "content")
            if not on_chain:
                if role in ("user", "assistant"):
                    abandoned += 1
                    abandoned_edits += sum(
                        1
                        for b in (content if isinstance(content, list) else [])
                        if isinstance(b, dict)
                        and b.get("type") == "toolCall"
                        and tracker.spec.classify_tool(str(b.get("name"))) == "files"
                    )
                continue
            if role == "user":
                text = _text(content)
                if text:
                    steps.append(
                        Step(index=len(steps), kind="user", summary=one_line(text), **base)
                    )
            elif role == "assistant":
                for block in content if isinstance(content, list) else []:
                    if not isinstance(block, dict):
                        continue
                    match block.get("type"):
                        case "text" if str(block.get("text", "")).strip():
                            steps.append(
                                Step(
                                    index=len(steps),
                                    kind="assistant",
                                    summary=one_line(str(block["text"])),
                                    **base,
                                )
                            )
                        case "thinking" if str(block.get("thinking", "")).strip():
                            steps.append(
                                Step(
                                    index=len(steps),
                                    kind="reasoning",
                                    summary=one_line(str(block["thinking"])),
                                    **base,
                                )
                            )
                        case "toolCall":
                            new = self._tool_steps(
                                len(steps), block, parsed.results, tracker, base, summary.cwd
                            )
                            if block.get("name") == "task":
                                self._note_tasks(block, tracker, new[0], task_calls)
                            steps.extend(new)

        if abandoned_edits:
            tracker.warnings.append(
                f"{abandoned_edits} file edit(s) sit on abandoned branches. If a branch switch"
                " kept the code changes, reconstruction from the active branch will differ."
            )
        steps, renumbered = self._attach_ledger(path, summary, steps, tracker)
        task_calls = {
            name: [(ts, renumbered[i]) for ts, i in calls] for name, calls in task_calls.items()
        }
        steps = self._merge_subagents(path, steps, task_calls, tracker)
        return Run(
            **summary.model_dump(),
            steps=steps,
            counts=count_steps(steps),
            diagnostics=tracker.diagnostics(summary.version, abandoned),
        )

    def _read(self, path: Path, tracker: DriftTracker) -> _Parse:
        parsed = _Parse()
        for line in iter_lines(path):
            obj = parse_json(line.raw)
            if obj is None:
                if line.raw.strip():
                    tracker.unparsable += 1
                continue
            tracker.observe(str(obj.get("type")), obj)
            entry_id = tracker.get(obj, "id")
            if obj.get("type") in ("session", "title"):
                continue
            parsed.entries.append(_Entry(line, obj, entry_id, tracker.get(obj, "parent")))
            if obj.get("type") == "message" and tracker.get(obj, "role") == "toolResult":
                call_id = tracker.get(obj, "call_id")
                if isinstance(call_id, str):
                    parsed.results[call_id] = _Result(obj, line, _ts(tracker.get(obj, "timestamp")))
        return parsed

    @staticmethod
    def _active_chain(entries: list[_Entry]) -> set[str]:
        by_id = {e.id: e for e in entries if e.id}
        leaf = next((e for e in reversed(entries) if e.id), None)
        chain: set[str] = set()
        while leaf is not None and leaf.id and leaf.id not in chain:
            chain.add(leaf.id)
            leaf = by_id.get(leaf.parent) if leaf.parent else None
        return chain

    def _tool_steps(
        self,
        index: int,
        block: dict[str, Any],
        results: dict[str, _Result],
        tracker: DriftTracker,
        base: dict[str, Any],
        cwd: str | None,
    ) -> list[Step]:
        """The tool call, plus a file_change step for files a shell command changed."""
        name = str(block.get("name"))
        call_id = str(block.get("id"))
        args = tracker.get(block, "arguments")
        args = args if isinstance(args, dict) else {}
        side: SideEffects = tracker.spec.classify_tool(name)
        result = results.get(call_id)
        sources = list(base["sources"])
        status: Literal["ok", "error"] | None = None
        records: list[_Record] = []
        if result is not None:
            sources.append(_ref(result.line))
            status = "error" if tracker.get(result.obj, "is_error") else "ok"
            records = self._records(name, args, tracker.get(result.obj, "details"), cwd, tracker)
        if name == "write" and _absolute(tracker.get(args, "write_path"), cwd or "/") is None:
            side = "none"  # written to an internal URL (local://, agent://), not a file
        elif side == "files":
            if status == "error":
                side = "none"  # the edit was rejected; nothing changed
            elif result is None:
                side = "opaque"  # no result recorded: the edit may or may not have happened
                tracker.warnings.append(f"{name} call {call_id} has no recorded result.")
            elif not records:
                side = "opaque"  # changed something we could not read back from the log
                tracker.missing["edit_path"] += 1
        in_call = side == "files"
        summary = (
            one_line(", ".join(display_path(r.path, cwd) for r in records))
            if in_call
            else summarize_input(args, INPUT_SUMMARY_KEYS)
        )
        step = Step(
            index=index,
            timestamp=base["timestamp"],
            ended_at=result.timestamp if result else None,
            kind="tool",
            tool=name,
            call_id=call_id,
            summary=summary,
            side_effects=side,
            effects=[self._effect(r) for r in records] if in_call else [],
            status=status,
            sources=sources,
        )
        if in_call or not records or status != "ok":
            return [step]
        changed = Step(
            index=index + 1,
            timestamp=result.timestamp if result else base["timestamp"],
            kind="file_change",
            tool=name,
            call_id=call_id,
            summary=one_line(", ".join(display_path(r.path, cwd) for r in records)),
            side_effects="files",
            effects=[self._effect(r) for r in records],
            status="ok",
            parent=index,
            sources=sources,
        )
        return [step, changed]

    def _records(
        self, tool: str | None, args: Any, details: Any, cwd: str | None, tracker: DriftTracker
    ) -> list[_Record]:
        """The files a call changed, in log order; the same list for parse and rebuild."""
        args = args if isinstance(args, dict) else {}
        details = details if isinstance(details, dict) else {}
        out: list[_Record] = []
        if tool == "write":
            path = _absolute(
                tracker.get(details, "write_path") or tracker.get(args, "write_path"), cwd
            )
            content = tracker.get(args, "write_content")
            if path:
                out.append(
                    _Record(path, "update", after=content if isinstance(content, str) else None)
                )
            return out
        if tool == "edit":
            items = tracker.get(details, "edit_files") or [details]
            fields = ("edit_path", "edit_op", "edit_diff", "edit_before", "edit_after")
        else:
            items = tracker.get(details, "shell_changes") or []
            fields = ("change_path", "change_op", "change_diff", "", "")
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            path_key, op_key, diff_key, before_key, after_key = fields
            logged = tracker.get(item, path_key)
            if logged is None and tool == "edit" and len(items) == 1:
                logged = tracker.get(args, path_key)  # Pi: the path is only in the arguments
            path = _absolute(logged, cwd)
            if path is None:
                continue
            op_value = tracker.get(item, op_key)
            op: Literal["add", "update", "delete"] = (
                "delete"
                if op_value == "delete"
                else "add"
                if op_value in ("add", "create")
                else "update"
            )
            diff = tracker.get(item, diff_key)
            before = tracker.get(item, before_key) if before_key else None
            after = tracker.get(item, after_key) if after_key else None
            out.append(
                _Record(
                    path,
                    op,
                    diff=self._numbered(diff) if isinstance(diff, str) else None,
                    before=before if isinstance(before, str) else None,
                    after=after if isinstance(after, str) else None,
                )
            )
        return out

    @staticmethod
    def _numbered(diff: str) -> str:
        """An edit's diff in omp's line-numbered form (`+N|text`)."""
        return diff

    @staticmethod
    def _effect(record: _Record) -> FileEffect:
        if record.diff is not None:
            added = len(_ADDED.findall(record.diff))
            removed = len(_REMOVED.findall(record.diff))
        else:
            added, removed = (count_lines(record.after), 0) if record.after else (0, 0)
        return FileEffect(
            path=record.path,
            op=record.op,
            added=added,
            removed=removed,
            before_known=record.before is not None,
            after_known=record.after is not None
            or (record.before is not None and record.diff is not None),
        )

    @staticmethod
    def _note_tasks(
        block: dict[str, Any],
        tracker: DriftTracker,
        step: Step,
        task_calls: dict[str, list[tuple[datetime | None, int]]],
    ) -> None:
        args = tracker.get(block, "arguments")
        tasks = args.get("tasks") if isinstance(args, dict) else None
        for task in tasks if isinstance(tasks, list) else []:
            name = task.get("name") if isinstance(task, dict) else None
            if isinstance(name, str):
                task_calls.setdefault(name, []).append((step.timestamp, step.index))

    def _merge_subagents(
        self,
        path: Path,
        steps: list[Step],
        task_calls: dict[str, list[tuple[datetime | None, int]]],
        tracker: DriftTracker,
    ) -> list[Step]:
        """Adds what this session's subagents did to files, in time order: their file
        changes, and their opaque steps (shell, code), which may have changed files too."""
        children = path.with_suffix("")
        kids: list[Step] = []
        for log in sorted(children.glob("*.jsonl")) if children.is_dir() else []:
            if log.name in NOT_SESSIONS:
                continue
            try:
                child = self.parse(log)
            except (OSError, ValueError):
                tracker.warnings.append(f"Subagent log {log.name} could not be read.")
                continue
            name = log.stem.rsplit(".", 1)[-1]
            parent = self._spawning_call(log, steps, tracker)
            if parent is None:  # older logs: match the task name instead
                calls = task_calls.get(name, [])
                started = child.started_at
                earlier = [i for ts, i in calls if ts is None or started is None or ts <= started]
                parent = earlier[-1] if earlier else (calls[-1][1] if calls else None)
            for s in child.steps:
                if not s.effects and s.side_effects not in ("opaque", "unknown"):
                    continue
                kids.append(
                    s.model_copy(
                        update={
                            "kind": "file_change" if s.effects else s.kind,
                            "summary": one_line(f"{name}: {s.summary}"),
                            "sidechain": True,
                            "parent": parent,
                            "sources": [
                                r.model_copy(update={"file": r.file or str(log)}) for r in s.sources
                            ],
                        }
                    )
                )
        if not kids:
            return steps
        # An edit lands when its result is logged, so parallel subagents interleave by that.
        kids.sort(key=_landing_order)
        merged: list[Step] = []
        k = 0
        for s in steps:
            while k < len(kids) and _before(kids[k], s):
                merged.append(kids[k])
                k += 1
            merged.append(s)
        merged.extend(kids[k:])
        return _renumber(merged, {id(s) for s in steps})[0]

    @staticmethod
    def _spawning_call(log: Path, steps: list[Step], tracker: DriftTracker) -> int | None:
        """The task call a subagent names in its session_init entry (omp 18.18 and later)."""
        for obj in head_objects(log, 20):
            if obj.get("type") == "session_init":
                call_id = tracker.get(obj, "parent_call_id")
                if not isinstance(call_id, str):
                    return None
                return next((s.index for s in steps if s.call_id == call_id), None)
        return None

    @staticmethod
    def _ledger_file(path: Path, summary: RunSummary) -> Path | None:
        """omp's change ledger: in the session's directory, which a subagent shares."""
        if summary.parent_session_id is None:
            candidates = [path.with_suffix("") / LEDGER]
        else:
            candidates = [path.parent / LEDGER, path.parent.parent / LEDGER]
        return next((c for c in candidates if c.is_file()), None)

    def _ledger(self, path: Path, summary: RunSummary) -> list[tuple[Line, dict[str, Any]]]:
        """This session's own ledger entries (the ledger also holds its subagents')."""
        ledger = self._ledger_file(path, summary)
        if ledger is None:
            return []
        agents = (
            {"Main"}
            if summary.parent_session_id is None
            else {path.stem, path.stem.rsplit(".", 1)[-1]}
        )
        out = []
        for line in iter_lines(ledger):
            entry = parse_json(line.raw)
            if entry is not None and entry.get("agent") in agents:
                out.append((line, entry))
        return out

    def _attach_ledger(
        self, path: Path, summary: RunSummary, steps: list[Step], tracker: DriftTracker
    ) -> tuple[list[Step], dict[int, int]]:
        """Joins ledger entries to the tool calls they happened in: checks for logged edits,
        and the changes of shell commands and other opaque tools, which the session log
        lacks. Returns the steps and where each old index moved."""
        ledger = self._ledger(path, summary)
        ledger_file = self._ledger_file(path, summary)
        if not ledger or ledger_file is None:
            return steps, {s.index: s.index for s in steps}
        calls = [s for s in steps if s.kind == "tool" and s.timestamp is not None]
        checks: dict[int, list[SourceRef]] = {}
        children: dict[int, list[Step]] = {}
        unmatched = 0
        for line, entry in ledger:
            at = _ledger_time(entry)
            changed = _absolute(entry.get("path"), summary.cwd)
            if entry.get("type") != "change" or at is None or changed is None:
                continue
            call = _call_at(calls, at, entry.get("tool"))
            if call is None:
                unmatched += 1
                continue
            ref = SourceRef(
                line=line.number, offset=line.offset, length=line.length, file=str(ledger_file)
            )
            if call.side_effects == "files":
                if any(e.path == changed for e in call.effects):
                    checks.setdefault(call.index, []).append(ref)
            elif call.side_effects in ("opaque", "unknown"):
                children.setdefault(call.index, []).append(
                    _ledger_step(entry, changed, at, call, ref, summary.cwd)
                )
        if unmatched:
            tracker.warnings.append(
                f"{unmatched} change ledger entr{'y' if unmatched == 1 else 'ies'} matched no"
                " tool call."
            )
        ordered: list[Step] = []
        for s in steps:
            if s.kind == "file_change" and s.parent in children:
                continue  # the ledger's record of the same shell command supersedes it
            if s.index in checks:
                s = s.model_copy(update={"sources": [*s.sources, *checks[s.index]]})
            ordered.append(s)
            ordered.extend(children.get(s.index, []))
        own = {id(s) for s in ordered if s.index >= 0}
        return _renumber(ordered, own)

    def changes(self, run: Run) -> list[Change]:
        tracker = DriftTracker(load_spec(self.spec_name))
        out: list[Change] = []
        for step in run.steps:
            if not step.effects:
                continue
            entries = [e for ref in _ledger_refs(step) if (e := read_ref(run, ref))]
            if step.sources and _is_ledger(step.sources[0]):
                out.extend(_ledger_change(step.index, e, entries[0]) for e in step.effects)
                continue
            args, details = self._call(run, step, tracker)
            records = self._records(step.tool, args, details, run.cwd, tracker)
            for effect, record in zip(step.effects, records, strict=False):
                change = self._change(step.index, effect, record)
                logged = next(
                    (e for e in entries if _absolute(e.get("path"), run.cwd) == effect.path), None
                )
                if logged is not None:
                    before, after = _fingerprints(logged)
                    change = replace(change, before_fingerprint=before, after_fingerprint=after)
                out.append(change)
        return out

    def _call(self, run: Run, step: Step, tracker: DriftTracker) -> tuple[Any, Any]:
        """A tool step's arguments and result details, read back from its log."""
        call = read_ref(run, step.sources[0]) if step.sources else None
        result = read_ref(run, step.sources[1]) if len(step.sources) > 1 else None
        content = tracker.get(call, "content") if call else None
        block = next(
            (
                b
                for b in (content if isinstance(content, list) else [])
                if isinstance(b, dict) and b.get("id") == step.call_id
            ),
            None,
        )
        args = tracker.get(block, "arguments") if block else None
        return args, tracker.get(result, "details") if result else None

    @staticmethod
    def _change(index: int, effect: FileEffect, record: _Record) -> Change:
        path = effect.path
        if record.op == "delete":
            return Change(index, path, "delete", before=record.before)
        if record.diff is not None:
            hunks = hunks_from_numbered(record.diff)
            if hunks:
                return Change(
                    index, path, record.op, hunks=hunks, before=record.before, after=record.after
                )
        if record.after is not None:
            return Change(index, path, record.op, before=record.before, after=record.after)
        reason = (
            "the logged diff has no changed lines" if record.diff else "no diff or content logged"
        )
        return Change(index, path, record.op, unreadable=reason)

    def truths(self, run: Run) -> list[Truth]:
        """Commits the agent made: the committed files, read from the repository."""
        out: list[Truth] = []
        for _, entry in self._ledger(Path(run.source_path), run):
            at, sha, paths = _ledger_time(entry), entry.get("sha"), entry.get("paths")
            if entry.get("type") != "commit" or at is None or not isinstance(sha, str):
                continue
            for rel in paths if isinstance(paths, list) else []:
                if isinstance(rel, str):
                    out.append(
                        Truth(
                            path=rel, at=at, content=None, source=f"commit {sha[:10]}", commit=sha
                        )
                    )
        return out

    def detail(self, run: Run, step: Step) -> StepDetail:
        raw = [obj for ref in step.sources if (obj := read_ref(run, ref))]
        detail = StepDetail(step=step, raw=truncate_strings(raw))
        if not raw:
            return detail
        tracker = DriftTracker(load_spec(self.spec_name))
        if _is_ledger(step.sources[0]):
            detail.input = {k: raw[0].get(k) for k in ("agent", "tool", "path", "base", "sum")}
            ops = _line_ops(raw[0].get("edit"))
            for effect in step.effects:
                shown = display_path(effect.path, run.cwd)
                text = _ops_to_diff(shown, ops) if ops else ""
                detail.diffs.append(FileDiff(path=effect.path, op=effect.op, diff=text))
            return detail
        content = tracker.get(raw[0], "content")
        if step.kind in ("user", "assistant"):
            detail.input = _text(content)
            return detail
        if step.kind == "reasoning":
            detail.input = _text(content, "thinking")
            return detail
        args, details = self._call(run, step, tracker)
        detail.input = args
        if len(raw) > 1:
            detail.result = self._result_text(tracker.get(raw[1], "content"))
        records = self._records(step.tool, args, details, run.cwd, tracker)
        for effect, record in zip(step.effects, records, strict=False):
            detail.diffs.append(self._diff(effect, record, run.cwd))
        return detail

    @staticmethod
    def _result_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "\n".join(
                str(b.get("text", "")) if b.get("type") == "text" else f"[{b.get('type')}]"
                for b in content
                if isinstance(b, dict)
            )
        return json.dumps(content)

    @staticmethod
    def _diff(effect: FileEffect, record: _Record, cwd: str | None) -> FileDiff:
        shown = display_path(effect.path, cwd)
        if record.diff:
            text = numbered_to_diff(shown, record.diff)
        elif record.after is not None:
            text = content_to_diff(shown, record.after, added=True)
        else:
            text = ""
        return FileDiff(path=effect.path, op=effect.op, diff=text)


def _renumber(ordered: list[Step], own: set[int]) -> tuple[list[Step], dict[int, int]]:
    """Gives steps their positions as indices. `parent` fields hold old indices of the steps
    in `own` (by object id); they follow those steps to their new positions."""
    moved = {s.index: i for i, s in enumerate(ordered) if id(s) in own}
    renumbered = [
        s.model_copy(
            update={"index": i, "parent": moved.get(s.parent) if s.parent is not None else None}
        )
        for i, s in enumerate(ordered)
    ]
    return renumbered, moved


def _is_ledger(ref: SourceRef) -> bool:
    return bool(ref.file and ref.file.endswith(LEDGER))


def _ledger_refs(step: Step) -> list[SourceRef]:
    return [ref for ref in step.sources if _is_ledger(ref)]


def _ledger_time(entry: dict[str, Any]) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(entry["at"]) / 1000, tz=UTC)
    except (KeyError, TypeError, ValueError):
        return None


def _call_at(calls: list[Step], at: datetime, tool: Any) -> Step | None:
    """The tool call a ledger entry was written during. Parallel calls from one message share
    a start time, so the call of the tool the entry names wins, then the one that ended
    first after `at` (the entry is written just before the call's result)."""
    running = [
        s
        for s in calls
        if s.timestamp is not None
        and s.timestamp <= at <= (s.ended_at or s.timestamp) + LEDGER_SLACK
    ]
    return min(
        running,
        key=lambda s: (
            s.tool != tool,
            abs(((s.ended_at or s.timestamp or at) - at).total_seconds()),
        ),
        default=None,
    )


def _fingerprints(entry: dict[str, Any]) -> tuple[str | None, str | None]:
    """Fingerprints of the content before and after a ledger change: `-` for a deleted file,
    None where the ledger recorded none (a null base is not a new file: edits to existing
    files often have one)."""
    if "sum" in entry:  # current ledgers: base fingerprint, line edits, hash of the result
        before, after = entry.get("base"), entry.get("sum")
    else:  # older ledgers: two fingerprints
        before, after = entry.get("before"), entry.get("after")
    return (
        before if isinstance(before, str) and before else None,
        after if isinstance(after, str) and after else None,
    )


def _line_ops(value: Any) -> list[LineOp] | None:
    if not isinstance(value, list):
        return None  # a fingerprint of the new content only
    ops: list[LineOp] = []
    for op in value:
        if not (isinstance(op, list) and len(op) == 3 and isinstance(op[2], list)):
            return None
        at, removed, inserted = op
        if not (isinstance(at, int) and isinstance(removed, int)):
            return None
        ops.append((at, removed, tuple(str(line) for line in inserted)))
    return ops


def _ledger_step(
    entry: dict[str, Any], path: str, at: datetime, call: Step, ref: SourceRef, cwd: str | None
) -> Step:
    """A change the session log lacks (a shell command's), as recorded by the ledger."""
    _, after = _fingerprints(entry)
    ops = _line_ops(entry.get("edit"))
    op: Literal["update", "delete"] = "delete" if after == ABSENT else "update"
    added = sum(len(ins) for _, _, ins in ops) if ops else 0
    removed = sum(n for _, n, _ in ops) if ops else 0
    return Step(
        index=-1,  # numbered by the caller
        timestamp=at,
        ended_at=call.ended_at or at,  # so it sorts right after the call that made it
        kind="file_change",
        tool=call.tool,
        call_id=call.call_id,
        summary=one_line(display_path(path, cwd)),
        side_effects="files",
        effects=[
            FileEffect(
                path=path,
                op=op,
                added=added,
                removed=removed,
            )
        ],
        status="ok",
        parent=call.index,
        sidechain=call.sidechain,
        sources=[ref],
    )


def _ledger_change(index: int, effect: FileEffect, entry: dict[str, Any]) -> Change:
    before, after = _fingerprints(entry)
    if after == ABSENT:
        return Change(
            index, effect.path, "delete", before_fingerprint=before, after_fingerprint=after
        )
    ops = _line_ops(entry.get("edit"))
    if ops is None:
        return Change(
            index,
            effect.path,
            "update",
            before_fingerprint=before,
            unreadable="omp logged only a fingerprint of the new content",
        )
    # The edits apply to empty content when the file is new.
    return Change(
        index,
        effect.path,
        "update",
        line_ops=ops,
        before_fingerprint=before,
        after_fingerprint=after,
    )


def _ops_to_diff(path: str, ops: list[LineOp]) -> str:
    out = [f"--- a/{path.lstrip('/')}", f"+++ b/{path.lstrip('/')}"]
    shift = 0
    for at, removed, inserted in sorted(ops, key=lambda op: op[0]):
        out.append(f"@@ -{at + 1},{removed} +{at + 1 + shift},{len(inserted)} @@")
        if removed:
            out.append(f"-[{removed} line(s); the ledger does not record their text]")
        out.extend("+" + line for line in inserted)
        shift += len(inserted) - removed
    return "\n".join(out) + "\n"


def _landed(step: Step) -> datetime | None:
    return step.ended_at or step.timestamp


def _landing_order(step: Step) -> float:
    landed = _landed(step)
    return landed.timestamp() if landed else float("inf")


def _before(kid: Step, step: Step) -> bool:
    landed = _landed(kid)
    return landed is not None and step.timestamp is not None and landed < step.timestamp
