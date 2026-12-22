"""Where steptrace reads agent sessions from, and extra folders the user adds."""

from pathlib import Path

from pydantic import BaseModel, Field
from rich.console import Group, RenderableType
from rich.table import Table
from rich.text import Text

from steptrace.model import Agent
from steptrace.operations import AnyOperation, Operation, OperationError, Progress, erase
from steptrace.redact import shown_path
from steptrace.store import (
    ADAPTERS,
    Settings,
    added_folders,
    same_folder,
    save_added_folders,
)

SUBFOLDERS: dict[Agent, tuple[str, ...]] = {
    "claude-code": ("projects",),
    "codex": ("sessions",),
    "omp": ("sessions", "agent/sessions"),
    "pi": ("sessions", "agent/sessions"),
    "copilot": ("workspaceStorage", "User/workspaceStorage"),
    "copilot-cli": ("session-state",),
    "gemini": ("tmp", ".gemini/tmp"),
    "antigravity": ("brain",),
}
"""Where the logs are inside an agent's own folder, so adding `~/.claude-work` works too."""


class FoldersInput(BaseModel):
    agent: Agent | None = Field(
        default=None, description="The agent whose sessions are in the folder (for --add)."
    )
    add: str | None = Field(default=None, description="Also read sessions from this folder.")
    remove: str | None = Field(default=None, description="Stop reading a folder added before.")


class FolderInfo(BaseModel):
    agent: Agent
    path: str
    source: str = Field(
        description='"default", the environment variable that points there, "found" (another '
        'place the agent has used) or "added".'
    )
    exists: bool
    logs: int = Field(description="Session log files in the folder.")


class FoldersOutput(BaseModel):
    folders: list[FolderInfo]
    message: str | None = None


def _logs(agent: Agent, path: Path) -> int:
    return len(ADAPTERS[agent].discover(path)) if path.is_dir() else 0


def _absolute(value: str) -> Path:
    path = Path(value.strip()).expanduser()
    if not path.is_absolute():
        raise OperationError(f"Give the full path of the folder, not {value!r}.")
    return path


def _add(settings: Settings, agent: Agent | None, value: str) -> str:
    if agent is None:
        raise OperationError("Choose the agent whose sessions are in the folder (--agent).")
    path = _absolute(value)
    if not path.is_dir():
        raise OperationError(f"{shown_path(str(path))} is not a folder.")
    path = next((path / s for s in SUBFOLDERS[agent] if _logs(agent, path / s)), path)
    path = path.resolve()
    for folder in settings.folders:
        if folder.agent == agent and same_folder(folder.path, path):
            return f"{shown_path(str(path))} is already read ({folder.source})."
    added = added_folders(settings.home)
    added[agent] = [*added.get(agent, []), str(path)]
    save_added_folders(settings.home, added)
    n = _logs(agent, path)
    if not n:
        return f"Added {shown_path(str(path))}, but it has no {agent} sessions yet."
    return f"Added {shown_path(str(path))}: {n} session log{'' if n == 1 else 's'}."


def _remove(settings: Settings, value: str) -> str:
    path = _absolute(value)
    added = added_folders(settings.home)
    kept = {a: [p for p in ps if not same_folder(Path(p), path)] for a, ps in added.items()}
    if kept != added:
        save_added_folders(settings.home, kept)
        return f"Removed {shown_path(str(path))}."
    for folder in settings.folders:
        if same_folder(folder.path, path):
            raise OperationError(
                f"{shown_path(str(path))} is not an added folder ({folder.source}), so it "
                "cannot be removed."
            )
    raise OperationError(f"{shown_path(str(path))} is not one of the folders.")


def _folders(args: FoldersInput, progress: Progress) -> FoldersOutput:
    if args.add and args.remove:
        raise OperationError("Add or remove a folder, not both at once.")
    message = None
    if args.add:
        message = _add(Settings.from_env(), args.agent, args.add)
    elif args.remove:
        message = _remove(Settings.from_env(), args.remove)
    settings = Settings.from_env()
    return FoldersOutput(
        folders=[
            FolderInfo(
                agent=f.agent,
                path=str(f.path),
                source=f.source,
                exists=f.path.is_dir(),
                logs=_logs(f.agent, f.path),
            )
            for f in settings.folders
        ],
        message=message,
    )


def _render_folders(out: FoldersOutput) -> RenderableType:
    table = Table(box=None, header_style="bold")
    for col in ("agent", "folder", "from", "sessions"):
        table.add_column(col, no_wrap=col != "folder")
    for f in out.folders:
        table.add_row(
            f.agent,
            shown_path(f.path),
            f.source,
            str(f.logs) if f.exists else Text("missing", style="yellow"),
        )
    parts: list[RenderableType] = [table]
    if out.message:
        parts.append(Text(out.message, style="green"))
    hint = "Another folder: steptrace folders --agent <agent> --add <folder>"
    parts.append(Text(hint, style="dim"))
    return Group(*parts)


OPERATIONS: list[AnyOperation] = [
    erase(
        Operation(
            name="folders",
            summary="Where sessions are read from; add folders the agents' defaults miss.",
            input_model=FoldersInput,
            output_model=FoldersOutput,
            run=_folders,
            render=_render_folders,
        )
    ),
]
