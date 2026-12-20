"""The adapter interface and shared log-reading plumbing."""

import json
import os
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from steptrace.model import Agent, Run, RunSummary, SourceRef, Step
from steptrace.patching import Hunk, LineOp, PatchChunk, Replacement

TAIL_BYTES = 256 * 1024


@dataclass(frozen=True, slots=True)
class Line:
    number: int
    offset: int
    length: int
    raw: bytes


def iter_lines(path: Path) -> Iterator[Line]:
    with path.open("rb") as f:
        offset = 0
        for number, raw in enumerate(f):
            yield Line(number, offset, len(raw), raw)
            offset += len(raw)


def head_objects(path: Path, max_lines: int) -> Iterator[dict[str, Any]]:
    for line in iter_lines(path):
        if line.number >= max_lines:
            return
        obj = parse_json(line.raw)
        if obj is not None:
            yield obj


def tail_objects(path: Path, max_bytes: int = TAIL_BYTES) -> list[dict[str, Any]]:
    """Complete JSON lines from the end of the file, oldest first."""
    size = path.stat().st_size
    with path.open("rb") as f:
        f.seek(max(0, size - max_bytes))
        chunk = f.read()
    lines = chunk.split(b"\n")
    if size > max_bytes:
        lines = lines[1:]  # first line is probably cut
    return [obj for raw in lines if (obj := parse_json(raw)) is not None]


def read_line(path: Path, offset: int, length: int) -> dict[str, Any] | None:
    with path.open("rb") as f:
        f.seek(offset)
        return parse_json(f.read(length))


def read_ref(run: Run, ref: SourceRef) -> dict[str, Any] | None:
    """The entry a step points at, in the run's log or the log the reference names."""
    return read_line(Path(ref.file or run.source_path), ref.offset, ref.length)


def parse_json(raw: bytes) -> dict[str, Any] | None:
    if not raw.strip():
        return None
    try:
        obj = json.loads(raw)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


class FileDiff(BaseModel):
    path: str
    op: str
    diff: str


class StepDetail(BaseModel):
    step: Step
    input: Any = None
    result: str | None = None
    diffs: list[FileDiff] = Field(default_factory=list)
    raw: list[dict[str, Any]] = Field(default_factory=list)


@dataclass(frozen=True)
class Change:
    """The content of one file effect, read from the log for reconstruction."""

    step: int
    path: str
    op: Literal["add", "update", "delete", "move"]
    move_to: str | None = None
    hunks: list[Hunk] | None = None
    """Patch to apply to the content before the change."""
    line_ops: list[LineOp] | None = None
    """Positional line edits to apply instead of a patch (omp's change ledger)."""
    replacements: list[Replacement] | None = None
    """Exact text replacements to apply instead of a patch (an edit tool that logs only the
    old and new text), in order."""
    range_edits: list[list[dict[str, Any]]] | None = None
    """Batches of editor edits (see `patching.apply_range_edits`) to apply in order instead
    of a patch. With op "add" they start from an empty file."""
    chunks: list[PatchChunk] | None = None
    """`*** Update File` chunks (see `patching.apply_chunks`) to apply instead of a patch."""
    logged_lf: bool = False
    """The log holds this change's text with LF line endings while the file may use CRLF
    (Gemini CLI): the change applies to the file with LF, and CRLF files keep CRLF."""
    before: str | None = None
    """Full content before the change, when the log has it (a check, not an input)."""
    after: str | None = None
    """Full content after the change, when the log has it."""
    before_fingerprint: str | None = None
    """A fingerprint of the content before the change (see `wyhash.matches`); a check."""
    after_fingerprint: str | None = None
    """A fingerprint of the content after the change; a check."""
    unreadable: str | None = None
    """Why the change could not be read back (drift, malformed patch)."""


@dataclass(frozen=True)
class Truth:
    """An independent record of a file's content at a moment (self-healing layer 3)."""

    path: str
    at: datetime
    content: str | None
    """None means the file did not exist."""
    source: str
    commit: str | None = None
    """When set, the content is the file in this commit of the session's repository (the
    agent committed it), read when the repository is known."""


class Adapter(Protocol):
    agent: Agent
    spec_name: str

    def discover(self, root: Path) -> list[Path]: ...

    def summarize(self, path: Path) -> RunSummary | None:
        """Fast metadata from the head and tail of the log; None if it is not a session."""
        ...

    def parse(self, path: Path) -> Run: ...

    def detail(self, run: Run, step: Step) -> StepDetail: ...

    def changes(self, run: Run) -> list[Change]:
        """Every file effect's content, in step order."""
        ...

    def truths(self, run: Run) -> list[Truth]:
        """Snapshots the agent kept on its own (e.g. Claude Code's file history)."""
        ...


def file_size(path: Path) -> int:
    return os.stat(path).st_size
