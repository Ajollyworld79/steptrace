"""The harness-neutral run format every adapter produces."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

type Agent = Literal[
    "claude-code", "codex", "omp", "pi", "copilot", "copilot-cli", "gemini", "antigravity"
]
"""copilot: GitHub Copilot's agent mode in VS Code; copilot-cli: GitHub Copilot CLI;
gemini: Gemini CLI; antigravity: Google Antigravity (the `agy` CLI, the app and the IDE)."""
type StepKind = Literal["user", "assistant", "reasoning", "tool", "file_change", "event"]
type SideEffects = Literal["none", "files", "opaque", "unknown"]
"""What a step may have changed on disk.

none: read-only. files: its file changes are recorded in `effects`. opaque: it can change
files without the log recording how (shell, code execution). unknown: a tool we have no
classification for.
"""


class SourceRef(BaseModel):
    """Where a step's raw entry lives in the agent's log, for lazy full-detail reads."""

    line: int
    offset: int
    length: int
    file: str | None = None
    """The log it is in, when not the run's own (omp subagent sessions)."""


class FileEffect(BaseModel):
    path: str
    op: Literal["add", "update", "delete", "move"]
    move_to: str | None = None
    added: int = 0
    removed: int = 0
    before_known: bool = False
    """The log holds the full file content before the change."""
    after_known: bool = False
    """The log holds the full file content after the change."""


class Step(BaseModel):
    index: int
    timestamp: datetime | None = None
    ended_at: datetime | None = None
    """When the tool result (or file change) was recorded."""
    kind: StepKind
    tool: str | None = None
    call_id: str | None = None
    summary: str = ""
    side_effects: SideEffects = "none"
    effects: list[FileEffect] = Field(default_factory=list)
    status: Literal["ok", "error"] | None = None
    sidechain: bool = False
    parent: int | None = None
    """Index of the enclosing tool step (Codex file changes made inside a tool call)."""
    sources: list[SourceRef] = Field(default_factory=list)


class RunSummary(BaseModel):
    id: str
    agent: Agent
    session_id: str
    short_id: str | None = None
    """Shortest prefix (at least 8 characters) that `resolve` maps to this session alone."""
    parent_session_id: str | None = None
    """Set for subagent threads: the session that spawned this one."""
    thread_source: str | None = None
    """Why the thread exists, e.g. `subagent` or `guardian_review`; None for user sessions."""
    source_path: str
    size_bytes: int
    title: str | None = None
    cwd: str | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    version: str | None = None
    git_branch: str | None = None
    git_commit: str | None = None


class Diagnostics(BaseModel):
    """Self-healing layers 1-2: what the adapter skipped or did not recognise."""

    adapter_spec: str
    version: str | None = None
    version_tested: bool = True
    unknown_entry_types: dict[str, int] = Field(default_factory=dict)
    unknown_fields: dict[str, list[str]] = Field(default_factory=dict)
    missing_fields: dict[str, int] = Field(default_factory=dict)
    unparsable_lines: int = 0
    abandoned_entries: int = 0
    warnings: list[str] = Field(default_factory=list)


class StepCounts(BaseModel):
    steps: int = 0
    tool_calls: int = 0
    file_changes: int = 0
    files_touched: int = 0
    opaque_steps: int = 0
    errors: int = 0


class Run(RunSummary):
    steps: list[Step]
    counts: StepCounts
    diagnostics: Diagnostics


def count_steps(steps: list[Step]) -> StepCounts:
    paths = {e.path for s in steps for e in s.effects}
    return StepCounts(
        steps=len(steps),
        tool_calls=sum(s.kind == "tool" for s in steps),
        file_changes=sum(bool(s.effects) for s in steps),
        files_touched=len(paths),
        opaque_steps=sum(s.side_effects == "opaque" for s in steps),
        errors=sum(s.status == "error" for s in steps),
    )
