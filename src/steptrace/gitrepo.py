"""Read-only access to the repository a session ran in, plus disposable clones of it.

Nothing here writes to the user's repository: reconstructions are built in a separate
`git clone --shared` (which borrows the object store read-only).
"""

import contextlib
import json
import os
import re
import shutil
import stat
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from steptrace.operations import OperationError


class GitError(Exception):
    pass


_COMMIT = re.compile(r"[0-9a-f]{7,64}")


def valid_commit(value: str) -> bool:
    """Commits and branches come from agent logs; never let one be read as a git option."""
    return bool(_COMMIT.fullmatch(value))


def remove_tree(path: Path) -> None:
    """Deletes a folder that holds a git repository. Git writes its objects read-only,
    which Windows refuses to delete until the flag is cleared."""

    def writable_then_retry(func: Callable[[str], object], name: str, _: BaseException) -> None:
        os.chmod(name, stat.S_IWRITE)
        func(name)

    shutil.rmtree(path, onexc=writable_then_retry)


def git_binary() -> str:
    found = shutil.which("git")
    if found is None:
        raise OperationError("git is not installed or not on PATH.")
    return found


def _git(cwd: Path, *args: str, input: bytes | None = None) -> bytes:
    # Arguments are passed as a list (no shell); values from logs are validated by callers.
    proc = subprocess.run(  # noqa: S603
        [git_binary(), "-C", str(cwd), *args],
        input=input,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise GitError(proc.stderr.decode(errors="replace").strip() or f"git {args[0]} failed")
    return proc.stdout


def common_dir(path: Path) -> Path | None:
    """The repository's own git folder, which all its worktrees share."""
    if not path.is_dir():
        return None
    try:
        out = _git(path, "rev-parse", "--git-common-dir").decode().strip()
    except GitError:
        return None
    return (path / out).resolve()


@dataclass(frozen=True)
class Commit:
    hash: str
    at: datetime
    subject: str


@dataclass(frozen=True)
class FileCommit:
    commit: Commit
    path: str
    """What the file was called then."""
    added: int
    removed: int


def toplevel(path: Path) -> Path | None:
    if not path.is_dir():
        return None
    try:
        return Path(_git(path, "rev-parse", "--show-toplevel").decode().strip())
    except GitError:
        return None


@dataclass(frozen=True)
class Repo:
    root: Path

    def has_commit(self, commit: str) -> bool:
        if not valid_commit(commit):
            return False
        try:
            _git(self.root, "cat-file", "-e", f"{commit}^{{commit}}")
        except GitError:
            return False
        return True

    def commit_before(self, moment: datetime, branch: str | None) -> str | None:
        """The last commit on `branch` (or any branch) made before `moment`."""
        stamp = moment.isoformat()
        refs = [branch] if branch and not branch.startswith("-") else []
        for ref in [*refs, "--all"]:
            try:
                out = _git(self.root, "rev-list", "-1", f"--before={stamp}", ref).decode().strip()
            except GitError:
                continue
            if out:
                return out
        return None

    def history(self, limit: int) -> list[Commit]:
        """HEAD and the commits before it on the same branch, newest first."""
        out = _git(
            self.root, "log", "--first-parent", f"--max-count={limit}", "-z",
            "--format=%H%n%cI%n%s", "HEAD",
        ).decode(errors="replace")  # fmt: skip
        commits = []
        for entry in out.split("\0"):
            if entry:
                hash_, at, subject = entry.split("\n", 2)
                commits.append(Commit(hash_, datetime.fromisoformat(at), subject.strip()))
        return commits

    def commit(self, commit: str) -> Commit:
        out = _git(self.root, "show", "--no-patch", "--format=%cI%n%s", commit)
        at, _, subject = out.decode(errors="replace").partition("\n")
        return Commit(commit, datetime.fromisoformat(at), subject.strip())

    def file_history(self, path: str) -> list[FileCommit]:
        """Commits that changed a file, newest first, also under its earlier names."""
        out = _git(
            self.root, "log", "--follow", "--numstat", "-z", "--format=%x01%H%x00%cI%x00%s",
            "HEAD", "--", path,
        ).decode(errors="replace")  # fmt: skip
        found = []
        for entry in out.split("\1")[1:]:
            hash_, at, subject, *stat = entry.split("\0")
            counts = stat[0].strip("\n").split("\t") if stat else []
            if len(counts) != 3:
                continue  # a merge that did not change the file itself
            added, removed, name = counts
            commit = Commit(hash_, datetime.fromisoformat(at), subject.strip())
            lines = [int(n) if n.isdigit() else 0 for n in (added, removed)]  # "-": binary
            # A rename has an empty name here, then the old and the new one.
            found.append(FileCommit(commit, name or stat[2], *lines))
        return found

    def bisect_order(self, bad: str, good: list[str]) -> list[str]:
        """Commits that may have introduced what `bad` has and `good` lack, the one that
        halves them best first. `bad` itself is among them."""
        out = _git(self.root, "rev-list", "--bisect-all", bad, *(f"^{g}" for g in good))
        return [line.split()[0] for line in out.decode().splitlines() if line]

    def parent(self, commit: str) -> str:
        """The first parent, or the empty tree for the very first commit."""
        try:
            return _git(self.root, "rev-parse", "--verify", f"{commit}^").decode().strip()
        except GitError:
            return (
                _git(self.root, "hash-object", "-t", "tree", "--stdin", input=b"").decode().strip()
            )

    def changes(self, old: str, new: str | None = None) -> list[str]:
        """Tracked files that differ between two commits, or a commit and the files on disk."""
        return self._paths(
            "diff", "--name-only", "--no-renames", "-z", old, *([new] if new else [])
        )

    def diff(self, old: str, new: str | None = None) -> str:
        args = ["--no-color", "--no-ext-diff", "--no-textconv", old, *([new] if new else [])]
        return _git(self.root, "--no-optional-locks", "diff", *args).decode(errors="replace")

    def untracked(self) -> list[str]:
        """New files git does not ignore."""
        return self._paths("ls-files", "--others", "--exclude-standard", "-z")

    def tracked(self, commit: str, paths: list[str]) -> set[str]:
        """Those of `paths` that exist at `commit`."""
        return set(self._paths("ls-tree", "-r", "--name-only", "-z", commit, "--", *paths))

    def _paths(self, *args: str) -> list[str]:
        # Reading must not touch the user's repository, not even to refresh its index.
        out = _git(self.root, "--no-optional-locks", *args)
        return [p for p in out.decode(errors="surrogateescape").split("\0") if p]

    def switch_to(self, commit: str) -> None:
        """Only for steptrace's own clones: discards everything but ignored files."""
        if not valid_commit(commit):
            raise GitError(f"not a commit id: {commit!r}")
        _git(self.root, "checkout", "--quiet", "--force", "--detach", commit)
        _git(self.root, "clean", "--quiet", "--force", "-d")

    def read_files(self, commit: str, paths: list[str]) -> dict[str, bytes | None]:
        """Contents at `commit` as a checkout would write them (line endings per
        `core.autocrlf` and .gitattributes, as the agent saw the files); None for paths
        that do not exist there."""
        if not paths:
            return {}
        request = "".join(f"{commit}:{p}\n" for p in paths).encode()
        out = _git(self.root, "cat-file", "--batch", input=request)
        result: dict[str, bytes | None] = {}
        pos = 0
        for path in paths:
            end = out.index(b"\n", pos)
            header = out[pos:end].split()
            pos = end + 1
            if header[-1] == b"missing":
                result[path] = None
                continue
            size = int(header[2])
            result[path] = out[pos : pos + size] if header[1] == b"blob" else None
            pos += size + 1
        # `--batch --filters` reports the unconverted size, so converted files are read
        # one by one, and only where a checkout would change them.
        for path in self._converted([p for p, data in result.items() if data is not None]):
            result[path] = _git(self.root, "cat-file", "--filters", f"{commit}:{path}")
        return result

    def _converted(self, paths: list[str]) -> list[str]:
        """Paths a checkout writes differently from the stored blob: CRLF line endings
        (Git for Windows sets `core.autocrlf=true`), or a filter such as Git LFS."""
        if not paths:
            return []

        def config(key: str) -> str:
            try:
                return _git(self.root, "config", "--get", key).decode().strip().lower()
            except GitError:
                return ""

        if config("core.autocrlf") == "true" or config("core.eol") == "crlf":
            return paths
        out = _git(self.root, "check-attr", "-z", "eol", "filter", "--", *paths).split(b"\0")
        converted = {
            out[i].decode()
            for i in range(0, len(out) - 2, 3)
            if (out[i + 1], out[i + 2]) == (b"eol", b"crlf")
            or (out[i + 1] == b"filter" and out[i + 2] not in (b"unspecified", b"unset"))
        }
        return [p for p in paths if p in converted]

    def modified_paths(self) -> list[str]:
        """Tracked files that differ from HEAD in the working tree (including deleted)."""
        out = _git(self.root, "diff", "--name-only", "-z", "HEAD")
        return [p for p in out.decode().split("\0") if p]

    def restore(self, commit: str, paths: list[str]) -> None:
        if not valid_commit(commit):
            raise GitError(f"not a commit id: {commit!r}")
        _git(self.root, "checkout", commit, "--", *paths)

    def clone_at(self, dest: Path, commit: str) -> None:
        if not valid_commit(commit):
            raise GitError(f"not a commit id: {commit!r}")
        _git(
            dest.parent, "clone", "--quiet", "--shared", "--no-checkout", str(self.root), str(dest)
        )
        _git(dest, "checkout", "--quiet", "--detach", commit)


# ---------------------------------------------------------------- finding moved repos

REMEMBERED = "repos.json"


def moved_repos(home: Path) -> dict[str, str]:
    try:
        data = json.loads((home / REMEMBERED).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def remember(home: Path, cwd: str, root: Path) -> None:
    data = moved_repos(home)
    if data.get(cwd) == str(root):
        return
    data[cwd] = str(root)
    home.mkdir(parents=True, exist_ok=True)
    (home / REMEMBERED).write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")


def _search_dirs() -> list[Path]:
    extra = os.environ.get("STEPTRACE_REPO_SEARCH")
    if extra:
        return [Path(p).expanduser() for p in extra.split(os.pathsep) if p]
    home = Path.home()
    dirs = [home]
    with contextlib.suppress(OSError):
        dirs += sorted(
            p
            for p in home.iterdir()
            if p.is_dir() and not p.name.startswith(".") and p.name != "Library"
        )
    return dirs


@dataclass(frozen=True)
class Located:
    repo: Repo
    old_root: Path
    """Where the repository was when the session ran; log paths are relative to this."""
    how: str


def locate(
    home: Path, cwd: str | None, *, explicit: str | None, accept: Callable[[Repo], bool]
) -> Located:
    """Finds the session's repository, also after it was moved.

    Tried in order: an explicit path, a remembered move, the session's cwd, then a directory
    with the cwd's name under the home directory (or STEPTRACE_REPO_SEARCH). `accept` checks a
    candidate (e.g. that it contains the session's base commit). Moves found by search or
    given explicitly are remembered in ~/.steptrace/repos.json.
    """
    if not cwd:
        raise OperationError("The session has no working directory recorded.")
    old = Path(cwd)
    candidates: list[tuple[Path, str]] = []
    if explicit:
        candidates.append((Path(explicit).expanduser(), "given with --repo"))
    if cwd in (remembered := moved_repos(home)):
        candidates.append((Path(remembered[cwd]), "remembered move"))
    candidates.append((old, "session cwd"))
    candidates += [(d / old.name, "found by name") for d in _search_dirs()]

    tried: list[str] = []
    for path, how in candidates:
        root = toplevel(path)
        if root is None or root in (Path(t) for t in tried):
            continue
        tried.append(str(root))
        repo = Repo(root)
        if not accept(repo):
            if explicit and how == "given with --repo":
                raise OperationError(f"{root} does not contain this session's history.")
            continue
        if how == "session cwd":
            old_root = root  # cwd may be a subdirectory; log paths live under the toplevel
        else:
            old_root = old
            remember(home, cwd, root)
        return Located(repo, old_root, how)
    hint = f" Tried: {', '.join(tried)}." if tried else ""
    raise OperationError(
        f"Could not find the git repository for {cwd}.{hint} If it moved, pass --repo PATH."
    )
