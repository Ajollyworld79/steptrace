"""The sessions that worked in a repository, whichever agent and folder they ran in."""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from steptrace.gitrepo import Repo, common_dir, moved_repos, toplevel
from steptrace.model import RunSummary
from steptrace.operations import OperationError
from steptrace.store import Settings, list_runs


@dataclass(frozen=True)
class ProjectSession:
    summary: RunSummary
    repo: str | None
    """Where the repository is now, when that is not where the session ran."""
    root: Path
    """The repository when the session ran; its paths are below it."""


def project_folder(given: str | None) -> tuple[Path, Path]:
    """The folder a command is about (default: the current one) and its repository's root."""
    folder = Path(given or ".").expanduser().resolve()
    root = toplevel(folder)
    if root is None:
        raise OperationError(
            f"{folder} is not in a git repository. Run this in the project's folder, or give"
            " it with --repo."
        )
    return folder, root.resolve()


def project_sessions(
    settings: Settings, root: Path, since: datetime | None = None
) -> list[ProjectSession]:
    """The repository's sessions active after `since`, newest first, also from before the
    repository was moved and from its other worktrees."""
    mine = common_dir(root)
    moved = moved_repos(settings.home)
    places: dict[str, tuple[str | None, Path] | None] = {}

    def place(cwd: str) -> tuple[str | None, Path] | None:
        here = toplevel(Path(cwd))
        if here is not None:
            return (None, here) if common_dir(here) == mine else None
        now = Path(moved.get(cwd, root))
        same = now.is_dir() and common_dir(now) == mine and Path(cwd).name == root.name
        return (str(root), Path(cwd)) if same else None

    found = []
    for summary in list_runs(settings):
        if not summary.cwd or summary.ended_at is None:
            continue
        if since is not None and summary.ended_at < since:
            continue
        if summary.cwd not in places:
            places[summary.cwd] = place(summary.cwd)
        known = places[summary.cwd]
        if known is None:
            continue
        # A folder that is gone is matched by name; the commit, when logged, proves it.
        if known[0] and summary.git_commit and not Repo(root).has_commit(summary.git_commit):
            continue
        found.append(ProjectSession(summary, *known))
    return found
