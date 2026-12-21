"""GitHub Copilot adapter: agent mode in VS Code.

VS Code keeps chats in its User folder (`~/Library/Application Support/Code/User` on macOS,
`%APPDATA%\\Code\\User` on Windows, `~/.config/Code/User` on Linux):

- `workspaceStorage/<hash>/chatSessions/<session>.jsonl` (older chats: `.json`). A `.json`
  file is the whole session. A `.jsonl` file is a mutation log: kind 0 sets the initial
  state, 1 sets the value at the key path `k`, 2 pushes the values `v` onto the array at `k`
  (truncating it to `i` first when given), 3 deletes the key at `k`.
- `workspaceStorage/<hash>/chatEditingSessions/<session>/state.json`: the file edits.
  `timeline.operations` holds every edit in order of `epoch`: `create` with its initial
  content, `textEdit` with Monaco ranges (1-based lines, UTF-16 columns) and new text.
  `timeline.fileBaselines` holds a file's whole content when a request first edits it, and
  `timeline.checkpoints` the epoch where each request and each undo stop in it begins.
- `workspaceStorage/<hash>/workspace.json`: the folder (or `.code-workspace`) of the window.
- `globalStorage/emptyWindowChatSessions/<session>.json(l)`: chats without a folder.

A request holds the user's message and the response parts in order: markdown, `thinking`,
`toolInvocationSerialized` (a tool call), `textEditGroup` (a file the response edited) and
`undoStop` (separates one tool's edits from the next).

File contents are replayed from the baselines and operations, so every change carries the
file before and after it. A baseline that differs from the replay means the file changed
outside the chat between requests (Undo, the user, a formatter); that change becomes a step
of its own, so the rebuild follows what was on disk.

The log is one JSON document, so a step's `SourceRef` names (request, part) instead of a
line: `line` is the request's index and `offset` the part's index (-1: the request itself).
"""

import contextlib
import difflib
import json
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cache, lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse

from steptrace.adapters.base import Change, FileDiff, StepDetail, Truth, file_size
from steptrace.adapters.spec import DriftTracker, load_spec
from steptrace.adapters.text import content_to_diff, display_path, one_line, truncate_strings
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
from steptrace.patching import apply_range_edits, as_saved

SPEC = "copilot"
EDITING = "chatEditingSessions"
CREATE_TOOLS = {"copilot_createFile", "copilot_createNewJupyterNotebook"}
_LINK = re.compile(r"\[([^\]]*)\]\(([^)\s]+)\)")
"""A markdown link; tool messages link the files they touch: `Read [](file:///…)`."""
_COMMENT = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*.*?\*/', re.DOTALL)
_TRAILING_COMMA = re.compile(r",(\s*[}\]])")


# ---------------------------------------------------------------- reading the logs


def _load_chat(path: Path, tracker: DriftTracker) -> dict[str, Any]:
    if path.suffix == ".json":
        try:
            data = json.loads(path.read_bytes())
        except ValueError:
            tracker.unparsable += 1
            return {}
        return data if isinstance(data, dict) else {}
    state: Any = {}
    for raw in path.read_bytes().splitlines():
        if not raw.strip():
            continue
        try:
            mutation = json.loads(raw)
            if mutation.get("kind") == 0:
                state = mutation.get("v")
            else:
                _mutate(state, mutation)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            tracker.unparsable += 1
    return state if isinstance(state, dict) else {}


def _mutate(state: Any, mutation: dict[str, Any]) -> None:
    keys = mutation["k"]
    target = state
    for key in keys[:-1]:
        target = target[key]
    last = keys[-1] if keys else None
    match mutation["kind"]:
        case 1:
            target[last] = mutation.get("v")
        case 2:
            items = target[last] if last is not None else target
            if mutation.get("i") is not None:
                del items[mutation["i"] :]
            items.extend(mutation.get("v") or [])
        case 3:
            del target[last]
        case other:
            raise ValueError(f"unknown mutation kind {other}")


def _editing_state(chat: Path) -> Path:
    """`<storage>/chatSessions/<id>.json` -> `<storage>/chatEditingSessions/<id>/state.json`."""
    return chat.parent.parent / EDITING / chat.stem / "state.json"


def _load_editing(chat: Path, tracker: DriftTracker) -> dict[str, Any]:
    try:
        data = json.loads(_editing_state(chat).read_bytes())
    except OSError:
        return {}
    except ValueError:
        tracker.warnings.append("The editing state (state.json) is not valid JSON.")
        return {}
    if not isinstance(data, dict):
        return {}
    tracker.observe("editing", data)
    return data


def _stamp(chat: Path) -> tuple[str, int, int]:
    """Changes when the chat or its editing state does."""
    stamp = 0
    for p in (chat, _editing_state(chat)):
        with contextlib.suppress(OSError):
            stamp ^= p.stat().st_mtime_ns
    return str(chat), stamp, file_size(chat)


def _ms(value: Any) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return datetime.fromtimestamp(value / 1000, tz=UTC)


def _fs_path(uri: Any) -> str | None:
    """A file path for a VS Code URI (a dict with fsPath/path/scheme, or a URI string)."""
    if isinstance(uri, dict):
        if uri.get("scheme", "file") != "file":
            return None
        value = uri.get("fsPath") or uri.get("path")
        if not isinstance(value, str):
            return None
        return _windows(value)
    if isinstance(uri, str):
        parsed = urlparse(uri)
        if parsed.scheme not in ("file", ""):
            return None
        return _windows(unquote(parsed.path))
    return None


def _windows(path: str) -> str:
    # VS Code writes /c:/Users/… in URI paths; the file system path is c:\Users\….
    if re.match(r"^/[A-Za-z]:", path):
        return os.path.normpath(path[1:])
    return path


def _jsonc(text: str) -> Any:
    """A .code-workspace file: JSON with comments and trailing commas."""
    text = _COMMENT.sub(lambda m: m[0] if m[0].startswith('"') else "", text)
    return json.loads(_TRAILING_COMMA.sub(r"\1", text))


def _workspace_folders(chat: Path, tracker: DriftTracker) -> list[str]:
    """The window's folders: one, or those of a multi-root workspace."""
    if chat.parent.name != "chatSessions":
        return []  # a chat opened without a folder
    try:
        data = json.loads((chat.parent.parent / "workspace.json").read_bytes())
    except (OSError, ValueError):
        return []
    folder = _fs_path(tracker.get(data, "folder"))
    if folder:
        return [folder]
    workspace = _fs_path(tracker.get(data, "workspace"))
    if not workspace:
        return []
    try:
        config = _jsonc(Path(workspace).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for entry in config.get("folders", []) if isinstance(config, dict) else []:
        value = entry.get("path") if isinstance(entry, dict) else None
        if isinstance(value, str):
            out.append(os.path.normpath(os.path.join(os.path.dirname(workspace), value)))
    return out


@cache
def _git_root(folder: str) -> str | None:
    """The repository a folder is in, by its `.git` (a folder, or a file in worktrees)."""
    current = folder
    while True:
        if os.path.exists(os.path.join(current, ".git")):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


def _cwd(folders: list[str], edited: list[str]) -> str | None:
    """Where the session worked, as the edited files' paths name it (steptrace finds a moved
    repository from there by its name):

    1. the repository holding most of the edited files (a window can hold several, or edit
       files outside its folder);
    2. a window folder holding most of them, also where the project has moved since: VS Code
       updates the window's folder, not the paths logged in the chat;
    3. otherwise the common folder of the largest group of edited files, grouped by the two
       folders under the home folder (`~/Projects/app`) or the root;
    4. else the window's first folder.
    """
    roots = Counter(root for path in edited if (root := _git_root(os.path.dirname(path))))
    if roots:
        return roots.most_common(1)[0][0]
    logged: Counter[str] = Counter()
    for folder in folders:
        name = os.path.basename(folder.rstrip("/\\"))
        for path in edited:
            parts = Path(path).parts
            if name in parts[:-1]:
                logged[str(Path(*parts[: len(parts) - 1 - parts[-2::-1].index(name)]))] += 1
    if logged:
        return logged.most_common(1)[0][0]
    if edited:
        home = Path.home().parts
        groups: dict[tuple[str, ...], list[str]] = defaultdict(list)
        for path in edited:
            parts = Path(path).parts
            depth = len(home) + 2 if parts[: len(home)] == home else 3
            groups[parts[:depth]].append(os.path.dirname(path))
        largest = max(groups.values(), key=len)
        return os.path.commonpath(largest)
    return folders[0] if folders else None


# ---------------------------------------------------------------- replaying the edits


@dataclass
class _Edit:
    """What one tool (one undo stop) of a request did to one file, or a change made outside
    the chat between requests."""

    path: str
    stop: str | None
    before: str | None
    after: str | None
    outside: bool = False
    created: bool = False
    unreadable: str | None = None
    ranges: list[list[dict[str, Any]]] | None = None
    """Without an editing record: the response's own edits (batches of Monaco edits), which
    the rebuild applies to the file as it was."""


_UNKNOWN = object()


def _replay(editing: dict[str, Any], tracker: DriftTracker) -> dict[str, list[_Edit]]:
    """Every file edit per request id, in epoch order."""
    baselines: dict[tuple[str, str], str] = {}
    for item in tracker.get(editing, "baselines") or []:
        if isinstance(item, list) and len(item) == 2 and isinstance(item[1], dict):
            uri, _, request_id = str(item[0]).rpartition("::")
            path = _fs_path(uri)
            content = item[1].get("content")
            if path and isinstance(content, str):
                baselines[(path, request_id)] = content
    stops: dict[str, list[tuple[int, str | None]]] = defaultdict(list)
    for c in tracker.get(editing, "checkpoints") or []:
        if isinstance(c, dict) and isinstance(c.get("requestId"), str):
            stops[c["requestId"]].append((int(c.get("epoch", 0)), c.get("undoStopId")))
    for marks in stops.values():
        marks.sort(key=lambda m: m[0])

    operations = [o for o in tracker.get(editing, "operations") or [] if isinstance(o, dict)]
    current: dict[str, Any] = {}
    last_request: dict[str, str] = {}
    out: dict[str, list[_Edit]] = defaultdict(list)
    open_edits: dict[tuple[str, str | None, str], _Edit] = {}
    for op in sorted(operations, key=lambda o: int(o.get("epoch", 0))):
        file, request = _fs_path(op.get("uri")), op.get("requestId")
        if file is None or not isinstance(request, str):
            continue
        if last_request.get(file) != request:
            last_request[file] = request
            baseline = baselines.get((file, request))
            if baseline is not None:
                seen = current.get(file, _UNKNOWN)
                if seen is not _UNKNOWN and seen != baseline:
                    out[request].append(_Edit(file, None, seen, baseline, outside=True))
                current[file] = baseline
        epoch = int(op.get("epoch", 0))
        stop: str | None = next((s for e, s in reversed(stops.get(request, [])) if e < epoch), None)
        before = current.get(file, _UNKNOWN)
        if op.get("type") == "create":
            after: Any = op.get("initialContent") or ""
        elif op.get("type") == "textEdit" and isinstance(before, str):
            after = apply_range_edits(before, [e for e in op.get("edits") or [] if "range" in e])
        else:
            after = _UNKNOWN
        key = (request, stop, file)
        edit = open_edits.get(key)
        if edit is None:
            edit = _Edit(
                file,
                stop,
                before if isinstance(before, str) else None,
                None,
                created=op.get("type") == "create" and not isinstance(before, str),
            )
            if before is _UNKNOWN and op.get("type") != "create":
                edit.unreadable = "VS Code kept no copy of the file before this edit"
            out[request].append(edit)
            open_edits[key] = edit
        if after is _UNKNOWN:
            edit.unreadable = edit.unreadable or f"unknown edit operation {op.get('type')!r}"
        edit.after = after if isinstance(after, str) else None
        current[file] = after
    return out


# ---------------------------------------------------------------- building the run


@dataclass
class _Built:
    summary: RunSummary
    steps: list[Step]
    edits: dict[int, list[_Edit]]
    """The edits each file_change step made, by step index."""
    parts: dict[int, dict[str, Any]]
    """The raw part (or request) each step came from."""
    tracker: DriftTracker = field(repr=False)


def _counts(before: str | None, after: str | None) -> tuple[int, int]:
    old = (before or "").splitlines()
    new = (after or "").splitlines()
    added = removed = 0
    for line in difflib.unified_diff(old, new, lineterm="", n=0):
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return added, removed


def _effect(edit: _Edit) -> FileEffect:
    if edit.ranges is not None:
        edits = [e for batch in edit.ranges for e in batch if isinstance(e, dict) and "range" in e]
        added = sum(str(e.get("text") or "").count("\n") for e in edits)
        removed = sum(e["range"]["endLineNumber"] - e["range"]["startLineNumber"] for e in edits)
    else:
        added, removed = _counts(edit.before, edit.after)
    op: Literal["add", "update"] = "add" if edit.created else "update"
    known = edit.unreadable is None and edit.ranges is None
    return FileEffect(
        path=edit.path,
        op=op,
        added=added,
        removed=removed,
        before_known=known,
        after_known=known,
    )


def _part_text(tracker: DriftTracker, part: dict[str, Any]) -> str:
    value = tracker.get(part, "text")
    return value if isinstance(value, str) else ""


class CopilotAdapter:
    agent: Agent = "copilot"
    spec_name = SPEC

    def discover(self, root: Path) -> list[Path]:
        found: dict[Path, Path] = {}
        for pattern in ("*/chatSessions/*.json", "*/chatSessions/*.jsonl", "*.json", "*.jsonl"):
            for path in root.glob(pattern):
                key = path.with_suffix("")
                # A chat migrated to .jsonl can leave its old .json behind; the log wins.
                if key not in found or path.suffix == ".jsonl":
                    found[key] = path
        return sorted(found.values())

    def summarize(self, path: Path) -> RunSummary | None:
        return _summary(*_stamp(path))

    def parse(self, path: Path) -> Run:
        built = _build(*_stamp(path))
        if built is None:
            raise ValueError(f"{path} is not a Copilot chat session")
        return Run(
            **built.summary.model_dump(),
            steps=built.steps,
            counts=count_steps(built.steps),
            diagnostics=built.tracker.diagnostics(built.summary.version),
        )

    def changes(self, run: Run) -> list[Change]:
        built = _build(*_stamp(Path(run.source_path)))
        if built is None or len(built.steps) != len(run.steps):
            return [
                Change(s.index, e.path, e.op, unreadable="the chat changed since it was read")
                for s in run.steps
                for e in s.effects
            ]
        out = []
        for index, edits in sorted(built.edits.items()):
            for edit in edits:
                op: Literal["add", "update"] = "add" if edit.created else "update"
                if edit.unreadable:
                    out.append(Change(index, edit.path, op, unreadable=edit.unreadable))
                elif edit.ranges is not None:
                    out.append(Change(index, edit.path, op, range_edits=edit.ranges))
                else:
                    # The replay keeps split emoji halves so later edits can join them; the
                    # file on disk holds what the editor saved.
                    before = as_saved(edit.before) if edit.before is not None else None
                    after = as_saved(edit.after) if edit.after is not None else None
                    out.append(Change(index, edit.path, op, before=before, after=after))
        return out

    def truths(self, run: Run) -> list[Truth]:
        return []

    def detail(self, run: Run, step: Step) -> StepDetail:
        built = _build(*_stamp(Path(run.source_path)))
        detail = StepDetail(step=step)
        if built is None:
            return detail
        tracker = built.tracker
        part = built.parts.get(step.index, {})
        texts = part.get("_texts")
        if isinstance(texts, list):  # merged markdown or thinking parts
            detail.input = "\n\n".join(texts)
            return detail
        detail.raw = truncate_strings([part]) if part else []
        if step.kind == "user":
            detail.input = tracker.get(part, "message")
        elif step.kind == "tool":
            data = part.get("toolSpecificData")
            detail.input = {
                "tool": step.tool,
                "message": tracker.get(part, "invocation"),
                **({"details": data} if isinstance(data, dict) else {}),
            }
            result = part.get("resultDetails")
            if result is not None:
                detail.result = json.dumps(result, indent=2, ensure_ascii=False)
        for edit in built.edits.get(step.index, []):
            shown = display_path(edit.path, run.cwd)
            if edit.unreadable or edit.ranges is not None:
                text = ""  # the content around the edits is only known in a rebuild
            elif edit.before is None:
                text = content_to_diff(shown, edit.after or "", added=True)
            else:
                text = "\n".join(
                    difflib.unified_diff(
                        edit.before.splitlines(),
                        (edit.after or "").splitlines(),
                        f"a/{shown.lstrip('/')}",
                        f"b/{shown.lstrip('/')}",
                        lineterm="",
                    )
                )
            op: Literal["add", "update"] = "add" if edit.created else "update"
            detail.diffs.append(FileDiff(path=edit.path, op=op, diff=text))
        return detail


@cache
def _summary(path_text: str, stamp: int, size: int) -> RunSummary | None:
    """A session's metadata, cached per file version: reading a chat means parsing all of
    it, and `ls` reads every chat. Chats without a request (an opened panel) are skipped."""
    path = Path(path_text)
    tracker = DriftTracker(load_spec(SPEC))
    chat = _load_chat(path, tracker)
    requests = [r for r in tracker.get(chat, "requests") or [] if isinstance(r, dict)]
    if not requests:
        return None
    edited = _edited_files(_load_editing(path, tracker), requests, tracker)
    return _make_summary(path, size, chat, requests, edited, tracker)


def _edited_files(
    editing: dict[str, Any], requests: list[dict[str, Any]], tracker: DriftTracker
) -> list[str]:
    """Every file the session edited, from the editing record and the responses."""
    edited: set[str] = set()
    for op in tracker.get(editing, "operations") or []:
        if isinstance(op, dict) and (file := _fs_path(op.get("uri"))):
            edited.add(file)
    for request in requests:
        for part in tracker.get(request, "response") or []:
            if (
                isinstance(part, dict)
                and part.get("kind") == "textEditGroup"
                and (file := _fs_path(tracker.get(part, "uri")))
            ):
                edited.add(file)
    return sorted(edited)


def _make_summary(
    path: Path,
    size: int,
    chat: dict[str, Any],
    requests: list[dict[str, Any]],
    edited: list[str],
    tracker: DriftTracker,
) -> RunSummary | None:
    session_id = tracker.get(chat, "session_id") or path.stem
    if not isinstance(session_id, str):
        return None
    version = next((v for r in reversed(requests) if (v := tracker.get(r, "version"))), None)
    title = tracker.get(chat, "title")
    first = next(
        (m for r in requests if isinstance(m := tracker.get(r, "message"), str) and m.strip()),
        None,
    )
    times = [t for r in requests if (t := _ms(tracker.get(r, "request_time")))]
    started = _ms(tracker.get(chat, "created")) or (times[0] if times else None)
    ended = _ms(tracker.get(chat, "last_message")) or (times[-1] if times else started)
    return RunSummary(
        id=f"copilot:{session_id}",
        agent="copilot",
        session_id=session_id,
        source_path=str(path),
        size_bytes=size,
        title=one_line(title or first or "", 120) or None,
        cwd=_cwd(_workspace_folders(path, tracker), edited),
        started_at=started,
        ended_at=ended,
        version=str(version) if version else None,
    )


@lru_cache(maxsize=4)
def _build(path_text: str, stamp: int, size: int) -> _Built | None:
    path = Path(path_text)
    tracker = DriftTracker(load_spec(SPEC))
    chat = _load_chat(path, tracker)
    requests = [r for r in tracker.get(chat, "requests") or [] if isinstance(r, dict)]
    if not requests:
        return None
    tracker.observe("session", chat)
    editing = _load_editing(path, tracker)
    summary = _make_summary(
        path, size, chat, requests, _edited_files(editing, requests, tracker), tracker
    )
    if summary is None:
        return None
    replay = _replay(editing, tracker)
    builder = _Builder(tracker, summary.cwd)
    for i, request in enumerate(requests):
        tracker.observe("request", request)
        request_id = tracker.get(request, "request_id")
        edits = replay.pop(request_id, []) if isinstance(request_id, str) else []
        builder.request(i, request, edits)
    leftover = sum(len(v) for v in replay.values())
    if leftover:
        tracker.warnings.append(
            f"{leftover} file edit(s) belong to requests no longer in the chat; they are left out."
        )
    return _Built(summary, builder.steps, builder.edits, builder.parts, tracker)


class _Builder:
    """Turns requests into steps. A response's edits become file_change steps where the
    response shows them (a textEditGroup part), under the tool call before them."""

    def __init__(self, tracker: DriftTracker, cwd: str | None) -> None:
        self.tracker = tracker
        self.cwd = cwd
        self.steps: list[Step] = []
        self.edits: dict[int, list[_Edit]] = {}
        self.parts: dict[int, dict[str, Any]] = {}
        # Per request:
        self.at: datetime | None = None
        self.index = 0
        self.pending: list[_Edit] = []
        self.texts: list[str] = []
        self.text_kind: Literal["assistant", "reasoning"] = "assistant"
        self.text_part = 0
        self.tool: int | None = None
        self.tool_name: str | None = None
        self.stop: str | None = None

    def add(self, step: Step, source: dict[str, Any]) -> int:
        self.steps.append(step)
        self.parts[step.index] = source
        return step.index

    def plain(self, text: str) -> str:
        """Tool messages with their file links as paths: `Read [](file:///…/a.py)`."""

        def path(m: re.Match[str]) -> str:
            file = _fs_path(m[2]) if m[2].startswith("file:") else None
            return m[1] or (display_path(file, self.cwd) if file else m[2])

        return _LINK.sub(path, text)

    def emit(self, edit: _Edit, part: int) -> None:
        shown = display_path(edit.path, self.cwd)
        index = self.add(
            Step(
                index=len(self.steps),
                timestamp=self.at,
                kind="file_change",
                tool=None if edit.outside else self.tool_name,
                summary=one_line(
                    f"Changed outside the chat (Undo, your edits or a formatter): {shown}"
                    if edit.outside
                    else shown
                ),
                side_effects="files",
                effects=[_effect(edit)],
                status="ok",
                parent=None if edit.outside else self.tool,
                sources=[SourceRef(line=self.index, offset=part, length=0)],
            ),
            {},
        )
        self.edits[index] = [edit]

    def flush(self) -> None:
        joined = "\n\n".join(t for t in self.texts if t.strip())
        if joined.strip():
            self.add(
                Step(
                    index=len(self.steps),
                    timestamp=self.at,
                    kind=self.text_kind,
                    summary=one_line(joined),
                    sources=[SourceRef(line=self.index, offset=self.text_part, length=0)],
                ),
                {"_texts": list(self.texts)},
            )
        self.texts.clear()

    def emit_for(self, path: str, part: int) -> None:
        """This file's edits up to and including the current undo stop, in order."""
        due: list[_Edit] = []
        for edit in self.pending:
            if edit.path == path:
                due.append(edit)
                if edit.stop == self.stop:
                    break
        self.pending = [e for e in self.pending if all(e is not d for d in due)]
        for edit in due:
            self.emit(edit, part)

    def request(self, i: int, request: dict[str, Any], edits: list[_Edit]) -> None:
        tracker = self.tracker
        self.at = _ms(tracker.get(request, "request_time"))
        self.index = i
        self.tool = self.tool_name = self.stop = None
        self.text_kind = "assistant"
        recorded = bool(edits)
        for edit in edits:
            if edit.outside:
                self.emit(edit, -1)
        self.pending = [e for e in edits if not e.outside]

        message = tracker.get(request, "message")
        if isinstance(message, str) and message.strip():
            self.add(
                Step(
                    index=len(self.steps),
                    timestamp=self.at,
                    kind="user",
                    summary=one_line(message),
                    sources=[SourceRef(line=i, offset=-1, length=0)],
                ),
                {k: v for k, v in request.items() if k != "response"},
            )
        response = tracker.get(request, "response") or []
        for j, part in enumerate(response if isinstance(response, list) else []):
            if not isinstance(part, dict):
                continue
            kind = part.get("kind") or "markdownContent"
            tracker.observe(kind, part)
            if kind in ("markdownContent", "thinking"):
                wanted: Literal["assistant", "reasoning"] = (
                    "assistant" if kind == "markdownContent" else "reasoning"
                )
                if wanted != self.text_kind:
                    self.flush()
                    self.text_kind = wanted
                if not self.texts:
                    self.text_part = j
                self.texts.append(_part_text(tracker, part))
                continue
            if kind in ("inlineReference", "codeblockUri"):
                continue  # shown inside the surrounding markdown
            self.flush()
            if kind == "toolInvocationSerialized":
                self.tool_call(j, part)
            elif kind == "undoStop":
                self.stop = tracker.get(part, "stop_id")
            elif kind == "textEditGroup":
                path = _fs_path(tracker.get(part, "uri"))
                if path is None:
                    continue
                if any(e.path == path and e.stop == self.stop for e in self.pending):
                    self.emit_for(path, j)
                elif not recorded:
                    # No editing record for this request: the response's own edits, applied
                    # to the file as rebuilt, give the same result (checked on real chats).
                    batches = [b for b in part.get("edits") or [] if isinstance(b, list)]
                    created = self.tool_name in CREATE_TOOLS
                    self.emit(
                        _Edit(path, self.stop, None, None, created=created, ranges=batches), j
                    )
            elif kind == "warning" and (text := _part_text(tracker, part)):
                self.add(
                    Step(
                        index=len(self.steps),
                        timestamp=self.at,
                        kind="event",
                        summary=one_line(text),
                        sources=[SourceRef(line=i, offset=j, length=0)],
                    ),
                    part,
                )
        self.flush()
        for edit in self.pending:
            self.emit(edit, -1)
        self.pending = []

    def tool_call(self, j: int, part: dict[str, Any]) -> None:
        tracker = self.tracker
        name = str(tracker.get(part, "tool"))
        side: SideEffects = tracker.spec.classify_tool(name)
        command = tracker.get(part, "command")
        message = tracker.get(part, "past_tense") or tracker.get(part, "invocation")
        status: Literal["ok", "error"] | None = (
            "error"
            if tracker.get(part, "result_error")
            else "ok"
            if part.get("isComplete")
            else None
        )
        self.tool = self.add(
            Step(
                index=len(self.steps),
                timestamp=self.at,
                kind="tool",
                tool=name,
                call_id=tracker.get(part, "call_id"),
                summary=one_line(self.plain(str(command or message or name))),
                # A file tool's edits follow as file_change steps of their own.
                side_effects="none" if side == "files" else side,
                status=status,
                sidechain=bool(part.get("fromSubAgent")),
                sources=[SourceRef(line=self.index, offset=j, length=0)],
            ),
            part,
        )
        self.tool_name = name
