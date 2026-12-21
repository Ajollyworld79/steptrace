"""Claude Code adapter: ~/.claude/projects/<project>/<session>.jsonl.

Entries form a tree through `parentUuid` (`logicalParentUuid` across compactions). The
active history is the chain from the last entry back to the root. Parallel tool calls put
some tool results on side branches, so results are joined by `tool_use_id` regardless of
branch; other off-chain conversation (rewinds) is counted as abandoned.
"""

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
    read_line,
    tail_objects,
)
from steptrace.adapters.spec import DriftTracker, load_spec
from steptrace.adapters.text import (
    content_to_diff,
    count_lines,
    display_path,
    hunks_to_diff,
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
from steptrace.patching import PatchError, hunks_from_structured

SPEC = "claude_code"
HEAD_LINES = 400
INPUT_SUMMARY_KEYS = (
    "command", "file_path", "notebook_path", "path", "pattern", "query", "url",
    "description", "prompt", "skill",
)  # fmt: skip


def _ref(line: Line) -> SourceRef:
    return SourceRef(line=line.number, offset=line.offset, length=line.length)


def _ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _user_text(content: Any) -> str | None:
    """The human-written text of a user entry, or None for tool results and markup."""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        text = "\n".join(
            b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"
        )
    else:
        return None
    text = text.strip()
    if not text or text.startswith("<"):  # <command-name>, <local-command-stdout>, reminders
        return None
    return text


@dataclass
class _Result:
    block: dict[str, Any]
    tool_use_result: Any
    line: Line
    timestamp: datetime | None


@dataclass
class _Entry:
    line: Line
    obj: dict[str, Any]
    uuid: str | None
    parent: str | None


@dataclass
class _Parse:
    entries: list[_Entry] = field(default_factory=list)
    results: dict[str, _Result] = field(default_factory=dict)


class ClaudeCodeAdapter:
    agent: Agent = "claude-code"
    spec_name = SPEC

    def discover(self, root: Path) -> list[Path]:
        # One level only: <project>/<session>.jsonl. Subagent logs live deeper.
        return sorted(root.glob("*/*.jsonl"))

    def summarize(self, path: Path) -> RunSummary | None:
        spec = load_spec(SPEC)
        tracker = DriftTracker(spec)
        session_id = cwd = branch = version = title = None
        started: datetime | None = None
        for obj in head_objects(path, HEAD_LINES):
            session_id = session_id or tracker.get(obj, "session_id")
            cwd = cwd or tracker.get(obj, "cwd")
            branch = branch or tracker.get(obj, "git_branch")
            version = version or tracker.get(obj, "version")
            started = started or _ts(tracker.get(obj, "timestamp"))
            if title is None and obj.get("type") == "user" and not tracker.get(obj, "is_meta"):
                text = _user_text(tracker.get(obj, "content"))
                title = one_line(text, 120) if text else None
        ended = None
        custom_title = ai_title = None
        for obj in tail_objects(path):
            ended = _ts(tracker.get(obj, "timestamp")) or ended
            version = tracker.get(obj, "version") or version
            custom_title = tracker.get(obj, "custom_title") or custom_title
            ai_title = tracker.get(obj, "ai_title") or ai_title
        title = self._sidecar_title(path) or custom_title or ai_title or title
        if session_id is None:
            return None
        return RunSummary(
            id=f"claude-code:{session_id}",
            agent="claude-code",
            session_id=session_id,
            source_path=str(path),
            size_bytes=file_size(path),
            title=title,
            cwd=cwd,
            started_at=started,
            ended_at=ended or started,
            version=version,
            git_branch=branch,
        )

    @staticmethod
    def _sidecar_title(path: Path) -> str | None:
        sidecar = path.with_suffix("") / "custom-title.json"
        try:
            data = json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        title = data.get("customTitle") if isinstance(data, dict) else None
        return title if isinstance(title, str) and title else None

    def parse(self, path: Path) -> Run:
        spec = load_spec(SPEC)
        tracker = DriftTracker(spec)
        summary = self.summarize(path)
        if summary is None:
            raise ValueError(f"{path} has no Claude Code session id")

        parsed = self._read(path, tracker)
        chain = self._active_chain(parsed.entries, tracker)
        steps: list[Step] = []
        abandoned = abandoned_edits = 0

        for entry in parsed.entries:
            obj = entry.obj
            kind = obj.get("type")
            on_chain = entry.uuid is None or entry.uuid in chain
            if kind not in ("user", "assistant", "system"):
                continue
            if not on_chain:
                if kind == "user" and _user_text(tracker.get(obj, "content")) is None:
                    continue  # a parallel tool result; joined by tool_use_id below
                abandoned += 1
                content = tracker.get(obj, "content")
                if kind == "assistant" and isinstance(content, list):
                    abandoned_edits += sum(
                        1
                        for b in content
                        if isinstance(b, dict)
                        and b.get("type") == "tool_use"
                        and spec.classify_tool(str(b.get("name"))) == "files"
                    )
                continue
            steps.extend(self._steps_for(entry, parsed.results, tracker, start=len(steps)))

        if abandoned_edits:
            tracker.warnings.append(
                f"{abandoned_edits} file edit(s) sit on abandoned branches (rewinds). If a rewind"
                " kept the code changes, reconstruction from the active branch will differ."
            )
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
            kind = str(obj.get("type"))
            tracker.observe(kind, obj)
            uuid = tracker.get(obj, "uuid")
            parsed.entries.append(_Entry(line, obj, uuid, tracker.get(obj, "parent")))
            if kind == "user":
                content = tracker.get(obj, "content")
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "tool_result":
                            parsed.results[str(block.get("tool_use_id"))] = _Result(
                                block,
                                tracker.get(obj, "tool_result"),
                                line,
                                _ts(tracker.get(obj, "timestamp")),
                            )
        return parsed

    @staticmethod
    def _active_chain(entries: list[_Entry], tracker: DriftTracker) -> set[str]:
        by_uuid = {e.uuid: e for e in entries if e.uuid}
        leaf = next((e for e in reversed(entries) if e.uuid), None)
        chain: set[str] = set()
        while leaf is not None and leaf.uuid and leaf.uuid not in chain:
            chain.add(leaf.uuid)
            leaf = by_uuid.get(leaf.parent) if leaf.parent else None
        return chain

    def _steps_for(
        self,
        entry: _Entry,
        results: dict[str, _Result],
        tracker: DriftTracker,
        start: int,
    ) -> list[Step]:
        obj = entry.obj
        kind = obj.get("type")
        ts = _ts(tracker.get(obj, "timestamp"))
        sidechain = bool(tracker.get(obj, "sidechain", False))
        base = {"timestamp": ts, "sidechain": sidechain, "sources": [_ref(entry.line)]}

        if kind == "system":
            if obj.get("subtype") == "compact_boundary":
                return [Step(index=start, kind="event", summary="Context compacted", **base)]
            return []

        content = tracker.get(obj, "content", required=True)
        if kind == "user":
            if tracker.get(obj, "is_meta"):
                return []
            if obj.get("isCompactSummary"):
                return [Step(index=start, kind="event", summary="Compaction summary", **base)]
            text = _user_text(content)
            return [Step(index=start, kind="user", summary=one_line(text), **base)] if text else []

        steps: list[Step] = []
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            idx = start + len(steps)
            match block.get("type"):
                case "text" if block.get("text", "").strip():
                    steps.append(
                        Step(index=idx, kind="assistant", summary=one_line(block["text"]), **base)
                    )
                case "thinking" if block.get("thinking", "").strip():
                    steps.append(
                        Step(
                            index=idx, kind="reasoning", summary=one_line(block["thinking"]), **base
                        )
                    )
                case "tool_use":
                    steps.append(self._tool_step(idx, block, results, tracker, base))
        return steps

    def _tool_step(
        self,
        index: int,
        block: dict[str, Any],
        results: dict[str, _Result],
        tracker: DriftTracker,
        base: dict[str, Any],
    ) -> Step:
        name = str(block.get("name"))
        call_id = str(block.get("id"))
        tool_input = block.get("input") or {}
        side: SideEffects = tracker.spec.classify_tool(name)
        result = results.get(call_id)
        status: Literal["ok", "error"] | None = None
        effects: list[FileEffect] = []
        sources = list(base["sources"])
        if result is not None:
            status = "error" if result.block.get("is_error") else "ok"
            sources.append(_ref(result.line))
        if side == "files":
            if status == "error":
                side = "none"  # the edit was rejected; nothing changed
            elif result is None:
                side = "opaque"  # no result recorded: the edit may or may not have happened
                tracker.warnings.append(f"{name} call {call_id} has no recorded result.")
            else:
                effects = self._effects(name, tool_input, result.tool_use_result, tracker)
                if not effects:
                    side = "opaque"  # changed something we could not read back from the log
        return Step(
            index=index,
            timestamp=base["timestamp"],
            ended_at=result.timestamp if result else None,
            kind="tool",
            tool=name,
            call_id=call_id,
            summary=summarize_input(tool_input, INPUT_SUMMARY_KEYS),
            side_effects=side,
            effects=effects,
            status=status,
            sidechain=base["sidechain"],
            sources=sources,
        )

    def _effects(
        self, name: str, tool_input: dict[str, Any], tur: Any, tracker: DriftTracker
    ) -> list[FileEffect]:
        tur = tur if isinstance(tur, dict) else {}
        path = tracker.get(tur, "edit_path") or tracker.get(tool_input, "edit_path")
        if not isinstance(path, str):
            tracker.missing["edit_path"] += 1
            return []
        before = tracker.get(tur, "edit_before")
        hunks = tracker.get(tur, "edit_patch")
        after = tracker.get(tur, "edit_after") if name == "Write" else None
        if after is None and name == "Write":
            after = tool_input.get("content")
        created = tracker.get(tur, "edit_kind") == "create" or (name == "Write" and before is None)

        added = removed = 0
        if isinstance(hunks, list) and hunks:
            for hunk in hunks:
                for ln in hunk.get("lines", []) if isinstance(hunk, dict) else []:
                    added += ln.startswith("+")
                    removed += ln.startswith("-")
        elif created and isinstance(after, str):
            added = count_lines(after)
        elif name != "NotebookEdit":
            tracker.missing["edit_patch"] += 1

        before_known = isinstance(before, str)
        return [
            FileEffect(
                path=path,
                op="add" if created else "update",
                added=added,
                removed=removed,
                before_known=before_known,
                # Edit/MultiEdit results are reproducible from the before text and the patch.
                after_known=isinstance(after, str) or (before_known and isinstance(hunks, list)),
            )
        ]

    def changes(self, run: Run) -> list[Change]:
        path = Path(run.source_path)
        tracker = DriftTracker(load_spec(SPEC))
        out: list[Change] = []
        for step in run.steps:
            if not step.effects:
                continue
            refs = step.sources
            call = read_line(path, refs[0].offset, refs[0].length)
            result = read_line(path, refs[1].offset, refs[1].length) if len(refs) > 1 else None
            tool_input = self._tool_input(call, step.call_id, tracker)
            tur = tracker.get(result, "tool_result") if result else None
            tur = tur if isinstance(tur, dict) else {}
            for effect in step.effects:
                out.append(self._change(step, effect, tool_input, tur, tracker))
        return out

    @staticmethod
    def _tool_input(
        call: dict[str, Any] | None, call_id: str | None, tracker: DriftTracker
    ) -> dict[str, Any]:
        content = tracker.get(call, "content") if call else None
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("id") == call_id:
                value = block.get("input")
                return value if isinstance(value, dict) else {}
        return {}

    def _change(
        self,
        step: Step,
        effect: FileEffect,
        tool_input: dict[str, Any],
        tur: dict[str, Any],
        tracker: DriftTracker,
    ) -> Change:
        before = tracker.get(tur, "edit_before")
        before = before if isinstance(before, str) else None
        if step.tool == "Write":
            after = tracker.get(tur, "edit_after") or tracker.get(tool_input, "edit_input_content")
            if isinstance(after, str):
                return Change(step.index, effect.path, effect.op, before=before, after=after)
            return Change(step.index, effect.path, effect.op, unreadable="Write content missing")
        if step.tool == "NotebookEdit":
            return Change(
                step.index,
                effect.path,
                effect.op,
                unreadable="notebook edits are not logged as text",
            )
        hunks = tracker.get(tur, "edit_patch")
        if not isinstance(hunks, list):
            return Change(step.index, effect.path, effect.op, unreadable="structuredPatch missing")
        try:
            parsed = hunks_from_structured(hunks)
        except PatchError as exc:
            return Change(step.index, effect.path, effect.op, unreadable=str(exc))
        return Change(step.index, effect.path, effect.op, hunks=parsed, before=before)

    def truths(self, run: Run) -> list[Truth]:
        """Claude Code backs files up before editing them and at each checkpoint."""
        tracker = DriftTracker(load_spec(SPEC))
        log = Path(run.source_path)
        backups_dir = log.parents[2] / "file-history" / run.session_id
        if not backups_dir.is_dir() or not run.cwd:
            return []
        records: dict[tuple[str, str | None], Truth] = {}
        for line in iter_lines(log):
            if b"file-history" not in line.raw[:200]:
                continue
            obj = parse_json(line.raw)
            if obj is None:
                continue
            if obj.get("type") == "file-history-snapshot":
                backups = tracker.get(obj, "snapshot_backups") or {}
                pairs = list(backups.items()) if isinstance(backups, dict) else []
            elif obj.get("type") == "file-history-delta":
                pairs = [(tracker.get(obj, "delta_path"), tracker.get(obj, "delta_backup"))]
            else:
                continue
            for rel, backup in pairs:
                truth = self._truth(run.cwd, backups_dir, rel, backup, tracker)
                if truth is not None:
                    records.setdefault((truth.path, tracker.get(backup, "backup_file")), truth)
        return sorted(records.values(), key=lambda t: t.at)

    @staticmethod
    def _truth(
        cwd: str, backups_dir: Path, rel: Any, backup: Any, tracker: DriftTracker
    ) -> Truth | None:
        if not isinstance(rel, str) or not isinstance(backup, dict):
            return None
        at = _ts(tracker.get(backup, "backup_time"))
        if at is None:
            return None
        name = tracker.get(backup, "backup_file")
        if name is None:
            content = None
        else:
            try:
                # Bytes as written: text mode would turn CRLF files into LF on Windows.
                content = (backups_dir / str(name)).read_bytes().decode()
            except (OSError, UnicodeDecodeError):
                return None
        path = rel if Path(rel).is_absolute() else str(Path(cwd) / rel)
        return Truth(path=path, at=at, content=content, source=f"file-history {name or 'absent'}")

    def detail(self, run: Run, step: Step) -> StepDetail:
        path = Path(run.source_path)
        raw = [obj for ref in step.sources if (obj := read_line(path, ref.offset, ref.length))]
        detail = StepDetail(step=step, raw=truncate_strings(raw))
        if not raw:
            return detail
        tracker = DriftTracker(load_spec(SPEC))
        main = raw[0]
        content = tracker.get(main, "content")
        if step.kind == "tool" and isinstance(content, list):
            block = next(
                (b for b in content if isinstance(b, dict) and b.get("id") == step.call_id), None
            )
            detail.input = block.get("input") if block else None
        elif step.kind in ("user", "assistant", "reasoning") and isinstance(content, (list, str)):
            detail.input = self._full_text(content, step.kind)
        if len(raw) > 1:
            result_content = tracker.get(raw[1], "content")
            if isinstance(result_content, list):
                for b in result_content:
                    if isinstance(b, dict) and b.get("tool_use_id") == step.call_id:
                        detail.result = self._result_text(b.get("content"))
            tur = tracker.get(raw[1], "tool_result")
            for effect in step.effects:
                detail.diffs.append(self._diff(effect, tur, tracker, run.cwd))
        return detail

    @staticmethod
    def _full_text(content: Any, kind: str) -> str:
        if isinstance(content, str):
            return content
        block_type = "thinking" if kind == "reasoning" else "text"
        return "\n\n".join(
            b.get(block_type, "")
            for b in content
            if isinstance(b, dict) and b.get("type") == block_type
        )

    @staticmethod
    def _result_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "\n".join(
                b.get("text", "") if b.get("type") == "text" else f"[{b.get('type')}]"
                for b in content
                if isinstance(b, dict)
            )
        return json.dumps(content)

    @staticmethod
    def _diff(effect: FileEffect, tur: Any, tracker: DriftTracker, cwd: str | None) -> FileDiff:
        tur = tur if isinstance(tur, dict) else {}
        hunks = tracker.get(tur, "edit_patch")
        shown = display_path(effect.path, cwd)
        if isinstance(hunks, list) and hunks:
            text = hunks_to_diff(shown, hunks)
        elif effect.op == "add" and isinstance(after := tracker.get(tur, "edit_after"), str):
            text = content_to_diff(shown, after, added=True)
        else:
            text = ""
        return FileDiff(path=effect.path, op=effect.op, diff=text)
