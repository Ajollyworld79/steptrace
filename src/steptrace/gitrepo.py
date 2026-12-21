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


def _remembered(home: Path) -> dict[str, str]:
    try:
        data = json.loads((home / REMEMBERED).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def remember(home: Path, cwd: str, root: Path) -> None:
    data = _remembered(home)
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
    if cwd in (remembered := _remembered(home)):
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
