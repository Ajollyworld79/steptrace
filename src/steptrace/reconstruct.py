"""Rebuilds a session's files step by step and checks the result against independent truth.

Start from the repository at the session's base commit, then replay every recorded file
change in order. Each change is checked wherever the log or the agent kept something to
compare with (self-healing layer 3): the patch must apply, a logged before/after content
must match, and Claude Code's own file backups (or omp's ledger fingerprints, or commits the
agent made) must match the rebuilt file at their time.
When a check fails and the truth holds full content, the rebuild continues from that truth
(layer 4); when no truth exists the file is marked unknown rather than guessed.
"""

import json
import os
import re
from collections import defaultdict
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from steptrace.adapters.base import Change, Truth
from steptrace.blobs import BlobStore
from steptrace.gitrepo import Located, Repo, locate
from steptrace.model import Run
from steptrace.operations import OperationError
from steptrace.patching import (
    LineOp,
    PatchChunk,
    PatchError,
    Replacement,
    apply,
    apply_chunks,
    apply_line_ops,
    apply_range_edits,
    apply_replacements,
    as_saved,
)
from steptrace.store import ADAPTERS, Settings, cache_stamp, safe_name
from steptrace.wyhash import matches

RECON_VERSION = 3

WRITES = re.compile(
    r"sed\s+(-\w*\s+)*-i|perl\s+-\w*i|(?<![\d&])>>?\s*(?!/dev/null|&)[\w./\"'-]"
    r"|\btee\b|\bmv\s|\bcp\s|\brm\s|\btruncate\b"
    r"|\.write\(|write_text\(|write_bytes\(|open\([^)]*['\"][wa]b?\+?['\"]|writeFile|apply_patch"
    r"|\bgit\s+(checkout|restore|apply|stash|reset|merge|rebase|pull)\b|\bnpm\s+(i|install)\b"
    r"|\b(black|ruff\s+format|prettier|gofmt|rustfmt)\b|\s--fix\b"
)
"""Shell and code fragments that write files; read-only commands (grep, cat, sed -n) don't match."""

type FidelityStatus = Literal["ok", "uncertain", "mismatch", "opaque"]


class Check(BaseModel):
    step: int | None
    """None for checks against the final state."""
    path: str
    kind: Literal["patch", "before", "after", "backup"]
    ok: bool
    detail: str = ""


class StepFidelity(BaseModel):
    index: int
    status: FidelityStatus
    reasons: list[str] = Field(default_factory=list)


class FileVersion(BaseModel):
    step: int
    path: str
    """Relative to the repository root."""
    blob: str | None
    """Content digest; None when the file was deleted (or moved away)."""
    known: bool = True
    """False when the content after this step could not be determined."""


class Reconstruction(BaseModel):
    run_id: str
    repo: str
    located_by: str
    base_commit: str
    base_note: str
    versions: list[FileVersion]
    checks: list[Check]
    steps: list[StepFidelity]
    outside_repo: list[str]


class _Unknown:
    def __repr__(self) -> str:
        return "UNKNOWN"


UNKNOWN = _Unknown()
type Content = str | _Unknown | None  # None: the file does not exist


def relative_to_repo(path: str, old_root: Path) -> str | None:
    """`path` relative to the session's repository root, or None if outside it."""
    # Normalised first: `is_relative_to` compares text, so `<root>/../../x` would otherwise
    # count as inside and later be joined onto another root, escaping it.
    candidates = {Path(os.path.normpath(path))}
    if Path(path).parent.exists():
        candidates.add(Path(os.path.realpath(path)))
    root = Path(os.path.normpath(old_root))
    roots = {root, Path(os.path.realpath(old_root))} if old_root.exists() else {root}
    for candidate in candidates:
        for root in roots:
            if candidate.is_relative_to(root):
                return candidate.relative_to(root).as_posix()
    return None


def base_for(run: Run, home: Path, explicit_repo: str | None) -> tuple[Located, str, str]:
    """The session's repository and the commit its files are rebuilt from, with a note."""
    if run.agent == "codex":
        if not run.git_commit:
            raise OperationError(
                f"{run.id} ran outside a git repository (no commit recorded), so there is no"
                " base state to rebuild from."
            )
        commit: str = run.git_commit
        located = locate(
            home, run.cwd, explicit=explicit_repo, accept=lambda r: r.has_commit(commit)
        )
        return located, commit, f"commit recorded by Codex at session start ({commit[:10]})"

    started = run.started_at
    if started is None:
        raise OperationError(f"{run.id} has no start time to pick a base commit from.")

    def has_history(repo: Repo) -> bool:
        return repo.commit_before(started, run.git_branch) is not None

    located = locate(home, run.cwd, explicit=explicit_repo, accept=has_history)
    base = located.repo.commit_before(started, run.git_branch)
    if base is None:  # accepted above, so only a concurrent history rewrite gets here
        raise OperationError(f"{located.repo.root} has no commit before the session started.")
    branch = run.git_branch or "any branch"
    return (
        located,
        base,
        f"last commit on {branch} before the session started ({base[:10]}); uncommitted"
        " changes at that time are not in the base",
    )


class _Rebuild:
    def __init__(self, run: Run, located: Located, base_commit: str, blobs: BlobStore) -> None:
        self.run = run
        self.located = located
        self.base_commit = base_commit
        self.blobs = blobs
        self.state: dict[str, Content] = {}
        self.versions: list[FileVersion] = []
        self.checks: list[Check] = []
        self.status: dict[int, StepFidelity] = {}
        self.outside: set[str] = set()
        self.last_change: dict[str, int] = {}
        self.missing_at_base: set[str] = set()
        self.commands: dict[int, str] = {}

    def load_base(self, paths: set[str]) -> None:
        raw = self.located.repo.read_files(self.base_commit, sorted(paths))
        for path, data in raw.items():
            if data is None:
                self.state[path] = None
                self.missing_at_base.add(path)
                continue
            try:
                self.state[path] = data.decode()
            except UnicodeDecodeError:
                self.state[path] = UNKNOWN  # binary at base; agents only log text

    def mark(self, step: int, status: FidelityStatus, reason: str | None = None) -> None:
        current = self.status.get(step)
        rank = {"ok": 0, "opaque": 1, "uncertain": 2, "mismatch": 3}
        if current is None:
            current = self.status[step] = StepFidelity(index=step, status=status)
        elif rank[status] > rank[current.status]:
            current.status = status
        if reason:
            current.reasons.append(reason)

    def suspects(self, path: str, upto: int) -> str:
        """Explains a mismatch: which unlogged steps could have changed `path`.

        Opaque steps whose command mentions the file are named first and marked uncertain,
        so later bisects know the file's history is unreliable there.
        """
        since = self.last_change.get(path, -1)
        opaque = [
            s
            for s in self.run.steps
            if since < s.index < upto and s.side_effects in ("opaque", "unknown")
        ]
        if not opaque:
            return "no logged step in between could have changed it (edited outside the agent?)"
        name = Path(path).name
        writing = [
            s.index
            for s in opaque
            if (cmd := self.command(s.index)) and name in cmd and WRITES.search(cmd)
        ]
        for index in writing:
            self.mark(index, "uncertain", f"probably changed {path} without logging how")
        if writing:
            shown = ", ".join(f"#{i}" for i in writing[:8])
            more = " …" if len(writing) > 8 else ""
            return f"opaque steps that write to the file probably changed it: {shown}{more}"
        shown = ", ".join(f"#{s.index}" for s in opaque[:5]) + (" …" if len(opaque) > 5 else "")
        return f"opaque steps in between may have changed it: {shown}"

    def command(self, index: int) -> str:
        """The full input of an opaque step (the summary is truncated)."""
        if index not in self.commands:
            step = self.run.steps[index]
            value = ADAPTERS[self.run.agent].detail(self.run, step).input
            self.commands[index] = value if isinstance(value, str) else json.dumps(value)
        return self.commands[index]

    def check_truth(self, truth: Truth, rel: str, step: int | None) -> None:
        current = self.state.get(rel, UNKNOWN)
        label = f"backup ({truth.source})"
        if isinstance(current, _Unknown):
            detail = f"{label} filled an unknown state"
            self.checks.append(Check(step=step, path=rel, kind="backup", ok=True, detail=detail))
        elif current == truth.content:
            self.checks.append(Check(step=step, path=rel, kind="backup", ok=True, detail=label))
            return
        else:
            upto = step if step is not None else len(self.run.steps)
            detail = f"{label} differs from the rebuilt file; {self.suspects(rel, upto)}"
            self.checks.append(Check(step=step, path=rel, kind="backup", ok=False, detail=detail))
            if step is not None:
                self.mark(step, "mismatch", f"{rel}: {detail}")
        self.state[rel] = truth.content  # continue from the independent snapshot

    def apply_change(self, change: Change) -> None:
        rel = relative_to_repo(change.path, self.located.old_root)
        if rel is None:
            self.outside.add(change.path)
            self.mark(change.step, "ok", f"{change.path} is outside the repository")
            return
        step = change.step
        before = self.state.get(rel, UNKNOWN)
        # The log holds LF text for a CRLF file: apply it with LF, write CRLF back.
        crlf = change.logged_lf and isinstance(before, str) and "\r\n" in before
        if crlf and isinstance(before, str):
            before = before.replace("\r\n", "\n")

        if change.before is not None:
            if isinstance(before, _Unknown):
                self.mark(step, "ok")
            elif before != change.before:
                detail = f"logged content before the change differs; {self.suspects(rel, step)}"
                self.checks.append(
                    Check(step=step, path=rel, kind="before", ok=False, detail=detail)
                )
                self.mark(step, "mismatch", f"{rel}: {detail}")
            else:
                self.checks.append(Check(step=step, path=rel, kind="before", ok=True))
            before = change.before
        if change.before_fingerprint is not None and not isinstance(before, _Unknown):
            # A file the base cannot hold is explained by patch() below, not a mismatch.
            unknowable = before is None and rel in self.missing_at_base
            if matches(before, change.before_fingerprint):
                self.checks.append(
                    Check(step=step, path=rel, kind="before", ok=True, detail="fingerprint")
                )
            elif not (unknowable and rel not in self.last_change):
                detail = f"logged fingerprint before the change differs; {self.suspects(rel, step)}"
                self.checks.append(
                    Check(step=step, path=rel, kind="before", ok=False, detail=detail)
                )
                self.mark(step, "mismatch", f"{rel}: {detail}")
                before = UNKNOWN  # known to be wrong, and the log does not say what it was

        # A whole-file write (omp's write logs the content, not whether the file existed).
        full_write = change.range_edits is None and (
            change.op == "add" or (change.hunks is None and change.after is not None)
        )
        if change.chunks is not None:
            full_write = False
        after: Content
        if change.unreadable:
            after = UNKNOWN
            self.mark(step, "uncertain", f"{rel}: {change.unreadable}")
        elif full_write:
            after = change.after if change.after is not None else UNKNOWN
            self.mark(step, "ok")
        elif change.op == "delete":
            after = None
            self.mark(step, "ok")
        elif change.line_ops is not None:
            after = self.apply_ops(step, rel, before, change.line_ops)
        elif change.replacements is not None:
            after = self.replace(step, rel, before, change.replacements)
        elif change.range_edits is not None:
            after = self.apply_ranges(step, rel, before, change)
        elif change.chunks is not None:
            after = self.apply_patch_chunks(step, rel, before, change.chunks)
        else:
            after = self.patch(step, rel, before, change)

        if change.after is not None and not full_write and not isinstance(after, _Unknown):
            if after != change.after:
                detail = "rebuilt content differs from the logged result"
                self.checks.append(
                    Check(step=step, path=rel, kind="after", ok=False, detail=detail)
                )
                self.mark(step, "mismatch", f"{rel}: {detail}")
            else:
                self.checks.append(Check(step=step, path=rel, kind="after", ok=True))
        if change.after_fingerprint is not None and not isinstance(after, _Unknown):
            if matches(after, change.after_fingerprint):
                self.checks.append(
                    Check(step=step, path=rel, kind="after", ok=True, detail="fingerprint")
                )
            else:
                detail = "rebuilt content differs from the logged fingerprint"
                self.checks.append(
                    Check(step=step, path=rel, kind="after", ok=False, detail=detail)
                )
                self.mark(step, "mismatch", f"{rel}: {detail}")
                after = UNKNOWN
        if change.after is not None:
            after = change.after
        if crlf and isinstance(after, str):
            after = after.replace("\n", "\r\n")

        target = rel
        if change.op == "move" and change.move_to:
            moved = relative_to_repo(change.move_to, self.located.old_root)
            self.record(step, rel, None)
            if moved is None:
                self.outside.add(change.move_to)
                return
            target = moved
        self.record(step, target, after)

    def apply_ops(self, step: int, rel: str, before: Content, ops: list[LineOp]) -> Content:
        if isinstance(before, _Unknown):
            self.mark(step, "uncertain", f"{rel}: content before this step is unknown")
            return UNKNOWN
        creates = ops == [(0, 0, ops[0][2])] if ops else False
        if before is None and not creates and rel in self.missing_at_base:
            reason = (
                f"{rel}: not in the base commit (untracked or gitignored when the session"
                " started), so its earlier content is unknown"
            )
            self.mark(step, "uncertain", reason)
            return UNKNOWN
        try:
            result = apply_line_ops(before or "", ops)
        except PatchError as exc:
            detail = f"{exc}; {self.suspects(rel, step)}"
            self.checks.append(Check(step=step, path=rel, kind="patch", ok=False, detail=detail))
            self.mark(step, "mismatch", f"{rel}: {detail}")
            return UNKNOWN
        self.mark(step, "ok")
        return result

    def replace(
        self, step: int, rel: str, before: Content, replacements: list[Replacement]
    ) -> Content:
        if isinstance(before, _Unknown):
            self.mark(step, "uncertain", f"{rel}: content before this step is unknown")
            return UNKNOWN
        creates = all(not r.old for r in replacements)
        if before is None and not creates and rel in self.missing_at_base:
            reason = (
                f"{rel}: not in the base commit (untracked or gitignored when the session"
                " started), so its earlier content is unknown"
            )
            self.mark(step, "uncertain", reason)
            return UNKNOWN
        try:
            result = apply_replacements(before, replacements)
        except PatchError as exc:
            detail = f"{exc}; {self.suspects(rel, step)}"
            self.checks.append(Check(step=step, path=rel, kind="patch", ok=False, detail=detail))
            self.mark(step, "mismatch", f"{rel}: {detail}")
            return UNKNOWN
        self.checks.append(Check(step=step, path=rel, kind="patch", ok=True))
        self.mark(step, "ok")
        return result

    def apply_patch_chunks(
        self, step: int, rel: str, before: Content, chunks: list[PatchChunk]
    ) -> Content:
        if isinstance(before, _Unknown):
            self.mark(step, "uncertain", f"{rel}: content before this step is unknown")
            return UNKNOWN
        if before is None and rel in self.missing_at_base:
            reason = (
                f"{rel}: not in the base commit (untracked or gitignored when the session"
                " started), so its earlier content is unknown"
            )
            self.mark(step, "uncertain", reason)
            return UNKNOWN
        try:
            result = apply_chunks(before, chunks)
        except PatchError as exc:
            detail = f"{exc}; {self.suspects(rel, step)}"
            self.checks.append(Check(step=step, path=rel, kind="patch", ok=False, detail=detail))
            self.mark(step, "mismatch", f"{rel}: {detail}")
            return UNKNOWN
        self.checks.append(Check(step=step, path=rel, kind="patch", ok=True))
        self.mark(step, "ok")
        return result

    def apply_ranges(self, step: int, rel: str, before: Content, change: Change) -> Content:
        if change.op == "add":
            before = ""
        elif isinstance(before, _Unknown):
            self.mark(step, "uncertain", f"{rel}: content before this step is unknown")
            return UNKNOWN
        elif before is None:
            reason = (
                f"{rel}: not in the base commit (untracked or gitignored when the session"
                " started), so its earlier content is unknown"
                if rel in self.missing_at_base
                else f"the file does not exist in the rebuild; {self.suspects(rel, step)}"
            )
            self.mark(step, "uncertain" if rel in self.missing_at_base else "mismatch", reason)
            return UNKNOWN
        result = before
        for batch in change.range_edits or []:
            result = apply_range_edits(result, batch)
        self.mark(step, "ok")
        return as_saved(result)

    def patch(self, step: int, rel: str, before: Content, change: Change) -> Content:
        if change.hunks is None:
            self.mark(step, "uncertain", f"{rel}: no patch recorded")
            return UNKNOWN
        if not change.hunks:
            self.mark(step, "ok")
            return before  # a pure move
        if isinstance(before, _Unknown):
            self.mark(step, "uncertain", f"{rel}: content before this step is unknown")
            return UNKNOWN
        if before is None and rel in self.missing_at_base and rel not in self.last_change:
            # Not evidence of an unlogged change: the base commit simply cannot contain it.
            reason = (
                f"{rel}: not in the base commit (untracked or gitignored when the session"
                " started), so its earlier content is unknown"
            )
            self.mark(step, "uncertain", reason)
            return UNKNOWN
        try:
            result = apply(before or "", change.hunks)
        except PatchError as exc:
            detail = f"{exc}; {self.suspects(rel, step)}"
            if before is None:
                detail = f"the file does not exist in the rebuild; {self.suspects(rel, step)}"
            self.checks.append(Check(step=step, path=rel, kind="patch", ok=False, detail=detail))
            self.mark(step, "mismatch", f"{rel}: {detail}")
            return UNKNOWN
        detail = (
            f"applied {result.max_offset} lines away from its stated position"
            if result.max_offset
            else ""
        )
        self.checks.append(Check(step=step, path=rel, kind="patch", ok=True, detail=detail))
        self.mark(step, "ok")
        return result.text

    def record(self, step: int, rel: str, content: Content) -> None:
        self.state[rel] = content
        self.last_change[rel] = step
        if isinstance(content, _Unknown):
            self.versions.append(FileVersion(step=step, path=rel, blob=None, known=False))
        else:
            blob = self.blobs.put(content) if content is not None else None
            self.versions.append(FileVersion(step=step, path=rel, blob=blob))


def _read_commits(truths: list[Truth], located: Located) -> list[Truth]:
    """Fills in truths that point at a commit the agent made, from the repository.
    Their paths are relative to the repository root; commits it lacks are dropped."""
    out = [t for t in truths if t.commit is None]
    by_commit: dict[str, list[Truth]] = defaultdict(list)
    for truth in truths:
        if truth.commit is not None:
            by_commit[truth.commit].append(truth)
    for commit, group in by_commit.items():
        if not located.repo.has_commit(commit):
            continue
        files = located.repo.read_files(commit, sorted({t.path for t in group}))
        for truth in group:
            raw = files.get(truth.path)
            try:
                content = raw.decode() if raw is not None else None
            except UnicodeDecodeError:
                continue  # binary; agents only log text
            path = str(located.old_root / truth.path)
            out.append(replace(truth, path=path, content=content, commit=None))
    return sorted(out, key=lambda t: t.at)


def _change_time(run: Run, step: int) -> datetime | None:
    s = run.steps[step]
    return s.ended_at or s.timestamp


def rebuild(run: Run, settings: Settings, explicit_repo: str | None = None) -> Reconstruction:
    located, base_commit, base_note = base_for(run, settings.home, explicit_repo)
    adapter = ADAPTERS[run.agent]
    changes = adapter.changes(run)
    truths = _read_commits(adapter.truths(run), located)
    work = _Rebuild(run, located, base_commit, BlobStore(settings.home / "blobs"))

    paths: set[str] = set()
    for change in changes:
        for p in (change.path, change.move_to):
            if p and (rel := relative_to_repo(p, located.old_root)) is not None:
                paths.add(rel)
    truths_by_path: dict[str, list[Truth]] = defaultdict(list)
    for truth in truths:
        if (rel := relative_to_repo(truth.path, located.old_root)) is not None:
            truths_by_path[rel].append(truth)
            paths.add(rel)
    work.load_base(paths)

    for change in changes:
        rel = relative_to_repo(change.path, located.old_root)
        when = _change_time(run, change.step)
        if rel is not None and when is not None:
            pending = truths_by_path[rel]
            while pending and pending[0].at <= when:
                work.check_truth(pending.pop(0), rel, change.step)
        work.apply_change(change)
    for rel, pending in truths_by_path.items():
        for truth in pending:
            work.check_truth(truth, rel, None)

    for step in run.steps:
        if step.side_effects in ("opaque", "unknown") and step.index not in work.status:
            reason = "may change files without the log recording how"
            work.status[step.index] = StepFidelity(
                index=step.index, status="opaque", reasons=[reason]
            )

    return Reconstruction(
        run_id=run.id,
        repo=str(located.repo.root),
        located_by=located.how,
        base_commit=base_commit,
        base_note=base_note,
        versions=work.versions,
        checks=work.checks,
        steps=sorted(work.status.values(), key=lambda s: s.index),
        outside_repo=sorted(work.outside),
    )


def load_reconstruction(
    run: Run, settings: Settings, explicit_repo: str | None = None
) -> Reconstruction:
    """`rebuild`, cached while the log, specs and repository location are unchanged."""
    stamp = f"{cache_stamp(Path(run.source_path))}:{RECON_VERSION}:{explicit_repo or ''}"
    cache = settings.home / "cache" / "recon" / f"{run.agent}-{safe_name(run.session_id)}.json"
    try:
        cached = _CachedRecon.model_validate_json(cache.read_bytes())
    except (OSError, ValueError):
        cached = None
    if cached is not None and cached.stamp == stamp and Path(cached.recon.repo).is_dir():
        return cached.recon
    recon = rebuild(run, settings, explicit_repo)
    cache.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache.with_suffix(".tmp")
    tmp.write_text(_CachedRecon(stamp=stamp, recon=recon).model_dump_json(), encoding="utf-8")
    tmp.replace(cache)
    return recon


class _CachedRecon(BaseModel):
    stamp: str
    recon: Reconstruction
