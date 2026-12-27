"""history: who changed a file, when and why, across commits and every agent's sessions."""

import os
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field
from rich.console import Group, RenderableType
from rich.table import Table
from rich.text import Text

from steptrace.gitrepo import GitError, Repo
from steptrace.operations import (
    CHOICES,
    POSITIONAL,
    AnyOperation,
    Operation,
    OperationError,
    Progress,
    erase,
)
from steptrace.project import ProjectSession, project_folder, project_sessions
from steptrace.reconstruct import relative_to_repo
from steptrace.store import Settings, load_run


class HistoryInput(BaseModel):
    file: str = Field(
        description="The file, also one that is deleted by now, from the project's folder.",
        json_schema_extra={POSITIONAL: True},
    )
    repo: str | None = Field(
        default=None,
        description="The project's folder. Default: the current one.",
        json_schema_extra={CHOICES: "folders"},
    )
    limit: int = Field(default=30, ge=1, le=1000, description="Maximum number of changes.")


class FileChange(BaseModel):
    """A commit, or what one request in a session made the agent change."""

    kind: Literal["commit", "session"]
    at: datetime
    added: int
    removed: int
    text: str
    """The commit's subject, or the user's request."""
    commit: str | None = None
    run_id: str | None = None
    short_id: str | None = None
    agent: str | None = None
    title: str | None = None
    steps: list[int] = Field(default_factory=list)


class HistoryOutput(BaseModel):
    file: str
    repo: str
    names: list[str]
    """The file's name now and before it was renamed."""
    changes: list[FileChange]
    total: int


def _in_session(
    session: ProjectSession, settings: Settings, names: set[str], seen: set[tuple[str, datetime]]
) -> list[FileChange]:
    """`seen` has the changes already found: a parent session's log may include those of its
    subagents, which have a log of their own too."""
    run = load_run(settings, session.summary)
    changes: list[FileChange] = []
    request, current = "", None
    for step in run.steps:
        if step.kind == "user" and not step.sidechain:
            request, current = step.summary, None
        at = step.ended_at or step.timestamp
        if at is None:
            continue
        for effect in step.effects:
            paths = [p for p in (effect.path, effect.move_to) if p]
            if not any(relative_to_repo(p, session.root) in names for p in paths):
                continue
            if (effect.path, at) in seen:
                continue
            seen.add((effect.path, at))
            if current is None:
                current = FileChange(
                    kind="session", at=at, added=0, removed=0, text=request or run.title or "",
                    run_id=run.id, short_id=session.summary.short_id, agent=run.agent,
                    title=session.summary.title,
                )  # fmt: skip
                changes.append(current)
            current.at = at
            current.added += effect.added
            current.removed += effect.removed
            if step.index not in current.steps:
                current.steps.append(step.index)
    return changes


def _history(args: HistoryInput, progress: Progress) -> HistoryOutput:
    settings = Settings.from_env()
    folder, root = project_folder(args.repo)
    # Not resolved: a tracked link is a file of its own.
    path = Path(os.path.normpath(folder / Path(args.file).expanduser()))
    file = relative_to_repo(str(path), root)
    if file is None or path == root or path.is_dir():
        raise OperationError(f"{args.file} is not a file in {root}.")
    try:
        commits = Repo(root).file_history(file)
    except GitError as exc:
        raise OperationError(f"git could not read the repository: {exc}") from exc
    names = list(dict.fromkeys([file, *(c.path for c in commits)]))
    changes = [
        FileChange(
            kind="commit", at=c.commit.at, added=c.added, removed=c.removed,
            text=c.commit.subject, commit=c.commit.hash,
        )
        for c in commits
    ]  # fmt: skip
    seen: set[tuple[str, datetime]] = set()
    sessions = project_sessions(settings, root)
    for session in sorted(sessions, key=lambda s: s.summary.parent_session_id is not None):
        changes += _in_session(session, settings, set(names), seen)
    if not changes:
        raise OperationError(f"No commit or session on this machine changed {file}.")
    changes.sort(key=lambda c: c.at, reverse=True)
    return HistoryOutput(
        file=file, repo=str(root), names=names, changes=changes[: args.limit], total=len(changes)
    )


def _steps(steps: list[int]) -> str:
    shown = ", ".join(f"#{s}" for s in steps[:3])
    return shown + (f" … #{steps[-1]}" if len(steps) > 3 else "")


def _render(out: HistoryOutput) -> RenderableType:
    table = Table(box=None, header_style="bold", pad_edge=False)
    table.add_column("when", no_wrap=True)
    table.add_column("by", no_wrap=True)
    table.add_column("lines", no_wrap=True)
    table.add_column("why")
    for c in out.changes:
        by = f"commit {c.commit[:8]}" if c.commit else f"{c.short_id or c.run_id}"
        why = Text(c.text)
        if c.kind == "session":
            why.append(f"  ({c.agent}, {_steps(c.steps)})", style="dim")
        table.add_row(
            c.at.astimezone().strftime("%Y-%m-%d %H:%M"),
            Text(by, style="dim" if c.commit else "cyan"),
            Text.assemble((f"+{c.added}", "green"), "/", (f"-{c.removed}", "red")),
            why,
        )
    parts: list[RenderableType] = [Text(out.file, style="bold")]
    if len(out.names) > 1:
        parts.append(Text(f"Earlier: {', '.join(out.names[1:])}", style="dim"))
    parts.append(table)
    if out.total > len(out.changes):
        parts.append(
            Text(f"{out.total - len(out.changes)} older changes; use --limit", style="dim")
        )
    parts.append(Text("One change in full: steptrace step <id> <n>, or git show <commit>", "dim"))
    return Group(*parts)


OPERATIONS: list[AnyOperation] = [
    erase(
        Operation(
            name="history",
            summary="Show who changed a file, when and why, across commits and all sessions.",
            input_model=HistoryInput,
            output_model=HistoryOutput,
            run=_history,
            render=_render,
        )
    )
]
