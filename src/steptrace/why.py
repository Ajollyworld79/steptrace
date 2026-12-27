"""why: find what broke a test, without knowing which session, commit or day to look in.

The git history is the backbone, because it also holds changes no agent made. The search
first runs the test on the code as it is now, uncommitted changes included, then looks back
for a commit where it passes, and bisects between the two like `git bisect`. The sessions
that changed the same files before the culprit are then bisected step by step, so the answer
is a step with its request and reasoning when a log explains it, and a commit otherwise.

Everything runs in a clone of steptrace's own; the repository is only read.
"""

import hashlib
import itertools
import json
import shlex
import stat
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field
from rich.console import Group, RenderableType
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from steptrace.bisect import (
    CACHE_VERSION,
    BisectInput,
    BisectOutput,
    Clone,
    ExtraFile,
    OutcomeCache,
    SessionBisect,
    Verdict,
    clone_environment,
    digest_of,
    failing_tests,
    missing_dependency,
    render_bisect,
    run_test,
    verdict_of,
)
from steptrace.gitrepo import Commit, GitError, Repo, common_dir, moved_repos, toplevel
from steptrace.model import Run, RunSummary
from steptrace.operations import (
    CHOICES,
    POSITIONAL,
    AnyOperation,
    Operation,
    OperationError,
    Progress,
    erase,
)
from steptrace.reconstruct import load_reconstruction, relative_to_repo
from steptrace.report import commit_report
from steptrace.store import Settings, list_runs, load_run
from steptrace.test_commands import absolutize, last_passed

MAX_HISTORY = 5000
"""Commits looked back; reaching the oldest takes about 13 test runs."""
MAX_GAP_PROBES = 4
"""Extra commits tried between the first ones when none of those pass."""
MAX_SKIPS = 10
"""Commits that cannot be tested before the search settles for a range."""
MAX_SESSIONS = 3
"""Sessions bisected in search of the culprit's step."""
MAX_EXTRA_BYTES = 20_000_000
SESSION_WINDOW = timedelta(days=14)
"""How long before the culprit commit a session may have made the change; longer when the
commit before it is older."""
MAX_DIFF = 40_000


class WhyInput(BaseModel):
    test: str = Field(
        description="Shell command that fails now and used to pass: exit 0 = good, 125 = skip,"
        " anything else = bad. It runs in a clone of the repository.",
        json_schema_extra={POSITIONAL: True},
    )
    repo: str | None = Field(
        default=None,
        description="The project's folder; the test runs from there. Default: the current one.",
        json_schema_extra={CHOICES: "folders"},
    )
    setup: str | None = Field(
        default=None, description="Shell command run before the test in each state (e.g. npm ci)."
    )
    runs: int = Field(default=1, ge=1, le=20, description="Runs per state; the majority wins.")
    timeout: int = Field(
        default=300, ge=1, description="Seconds per run; a timeout counts as skip."
    )


class CommitInfo(BaseModel):
    hash: str
    at: datetime
    subject: str


class CommitProbe(BaseModel):
    commit: CommitInfo | None
    """None: the files as they are now, uncommitted changes included."""
    verdict: Verdict
    outcomes: list[Verdict]
    flaky: bool = False
    seconds: float = 0
    cached: bool = False
    output: str = ""
    """The end of the last run's combined output."""


class WhyOutput(BaseModel):
    test: str
    setup: str | None
    repo: str
    workdir: str
    result: Literal["found", "passes_now", "never_passed", "inconclusive"]
    culprit: CommitInfo | None = None
    """The first commit after which the test fails."""
    uncommitted: bool = False
    """The culprit is a change that is not committed yet."""
    last_good: CommitInfo | None = None
    files: list[str] = Field(default_factory=list)
    """Files the culprit changed."""
    diff: str = ""
    candidates: list[CommitInfo] = Field(default_factory=list)
    """When skips leave a range: the commits that could be the culprit."""
    session: BisectOutput | None = None
    """The agent session that made the change, bisected to the step."""
    session_title: str | None = None
    probes: list[CommitProbe]
    warnings: list[str] = Field(default_factory=list)
    report: str = ""
    """The result as Markdown, for an issue or for the agent that has to fix it."""


def _info(commit: Commit) -> CommitInfo:
    return CommitInfo(hash=commit.hash, at=commit.at, subject=commit.subject)


class CommitClone(Clone):
    """The clone the history is tested in. Ignored files (installed dependencies, build
    output) stay between commits, so `--setup` is only slow the first time."""

    def __init__(self, path: Path, repo: Repo, commit: str) -> None:
        super().__init__(path, repo, commit, {"why": str(repo.root)})
        self.placed: set[str] = set()

    def switch(self, commit: str, extra: dict[str, ExtraFile | None]) -> None:
        self._wait_for_new_second()
        # An extra file may be ignored by this commit's .gitignore, which cleaning respects.
        for path in self.placed:
            self._target(path).unlink(missing_ok=True)
        self.clone.switch_to(commit)
        self.place(extra)
        self.placed = set(extra)


@dataclass(frozen=True)
class _Session:
    run: Run
    repo: str | None
    """Where the repository is now, when that is not where the session ran."""
    root: Path
    """The repository when the session ran; its paths are below it."""


class _Why:
    def __init__(self, args: WhyInput, settings: Settings, progress: Progress) -> None:
        folder = Path(args.repo or ".").expanduser().resolve()
        root = toplevel(folder)
        if root is None:
            raise OperationError(
                f"{folder} is not in a git repository. Run this in the project's folder, or give"
                " it with --repo."
            )
        self.args = args.model_copy(update={"test": absolutize(args.test.strip(), folder)})
        self.settings = settings
        self.progress = progress
        self.root = root.resolve()
        self.repo = Repo(self.root)
        self.folder = folder.relative_to(self.root).as_posix()
        self.history = self.repo.history(MAX_HISTORY)
        self.index = {c.hash: i for i, c in enumerate(self.history)}
        self.head = self.history[0]
        self.warnings: list[str] = []
        self.untracked = set(self.repo.untracked())
        self.changed = sorted({*self.repo.changes(self.head.hash), *self.untracked})
        self.named = self._named_files()
        # A test nobody has committed yet is put into the older commits too.
        at_head = self.repo.tracked(self.head.hash, self.named) if self.named else set()
        self.overlay: dict[str, ExtraFile] = self._read([p for p in self.named if p not in at_head])
        key = hashlib.sha256(str(self.root).encode()).hexdigest()[:12]
        self.clone = CommitClone(settings.home / "bisect" / f"why-{key}", self.repo, self.head.hash)
        self.env = clone_environment(self.args.test, self.root, self.clone.path)
        self.cache = OutcomeCache(settings.home / "cache" / "bisect" / f"why-{key}.json")
        self.probes: dict[str | None, CommitProbe] = {}

    # ------------------------------------------------------------------ files

    def _named_files(self) -> list[str]:
        """Files of the repository the command names: `tests/test_a.py::test_b`,
        `tests.test_a.Case` or `./check.sh`."""
        try:
            words = shlex.split(self.args.test)
        except ValueError:
            return []
        base = self.root / self.folder
        found: dict[str, None] = {}
        for word in words:
            name = word.split("::")[0]
            parts = name.split(".")
            modules = ["/".join(parts[:n]) + ".py" for n in range(len(parts), 0, -1)]
            for candidate in [name, *modules]:
                path = base / candidate
                if not Path(candidate).is_absolute() and path.is_file():
                    if (rel := relative_to_repo(str(path), self.root)) is not None:
                        found[rel] = None
                    break
        known = (
            {*self.repo.tracked(self.head.hash, list(found)), *self.untracked} if found else set()
        )
        return [p for p in found if p in known]

    def _read(self, paths: list[str]) -> dict[str, ExtraFile]:
        """The files as they are on disk now; links and folders are left out."""
        files: dict[str, ExtraFile] = {}
        for rel in paths:
            path = self.root / rel
            info = path.lstat() if path.exists() else None
            if info is None or not stat.S_ISREG(info.st_mode):
                continue
            if info.st_size > MAX_EXTRA_BYTES:
                self.warnings.append(f"{rel} is new and very large, so the clone does not have it.")
                continue
            files[rel] = ExtraFile(path.read_bytes(), stat.S_IMODE(info.st_mode))
        return files

    # ---------------------------------------------------------------- testing

    def _name(self, commit: Commit | None) -> str:
        if commit is None:
            return "the code as it is now"
        return f"{commit.hash[:8]} ({commit.at:%Y-%m-%d}, {commit.subject[:60]})"

    def probe(self, commit: Commit | None) -> CommitProbe:
        """Tests a commit, or with None the files as they are now."""
        key = commit.hash if commit else None
        if key in self.probes:
            return self.probes[key]
        where = self._name(commit)
        extra: dict[str, ExtraFile | None] = dict(self.overlay)
        if commit is None:
            extra = dict.fromkeys(self.repo.changes(self.head.hash))
            extra |= self._read(self.changed)
        state = [key or f"{self.head.hash}+", digest_of(extra), self.folder]
        cache_key = hashlib.sha256(
            json.dumps([CACHE_VERSION, self.args.test, self.args.setup, *state]).encode()
        ).hexdigest()
        cached = self.cache.get(cache_key)
        if cached is not None and len(cached[0]) >= self.args.runs:
            outcomes = cached[0][: self.args.runs]
            verdict, flaky = verdict_of(outcomes)
            probe = CommitProbe(
                commit=_info(commit) if commit else None, verdict=verdict, outcomes=outcomes,
                flaky=flaky, cached=True, output=cached[1],
            )  # fmt: skip
        else:
            self.progress(f"Testing {where}")
            self.clone.switch(commit.hash if commit else self.head.hash, extra)
            folder = self.clone.path / self.folder
            outcome = run_test(self.args, folder if folder.is_dir() else self.clone.path, self.env)
            self.clone.used_at = max(self.clone.used_at, time.time())
            self.cache.put(cache_key, {"outcomes": outcome.outcomes, "output": outcome.output})
            probe = CommitProbe(commit=_info(commit) if commit else None, **outcome._asdict())
        if commit is not None and probe.verdict == "fail" and self._could_not_run(probe):
            probe.verdict = "skip"
        self.progress(f"{where}: {probe.verdict}" + (" (flaky)" if probe.flaky else ""))
        self.probes[key] = probe
        return probe

    def _could_not_run(self, probe: CommitProbe) -> bool:
        """Whether an old commit lacks a tool or package that the test finds in today's code:
        that says nothing about the bug."""
        now = self.probes.get(None) or self.probes.get(self.head.hash)
        return (
            now is not None
            and missing_dependency(probe.output, self.clone.path) is not None
            and missing_dependency(now.output, self.clone.path) is None
        )

    # -------------------------------------------------------------- searching

    def search(self) -> WhyOutput:
        if self.changed:
            now = self.probe(None)
            if now.verdict == "pass":
                return self._result("passes_now")
            if now.verdict == "skip":
                return self._result("inconclusive")
        head = self.probe(self.head)
        if head.verdict == "pass":
            if not self.changed:
                return self._result("passes_now")
            return self._result("found", uncommitted=True, last_good=self.head)
        if head.verdict == "skip":
            return self._result("inconclusive")
        oldest = self._same_test_since()
        good = self._last_pass(oldest)
        if good is None and oldest + 1 < len(self.history):
            # A named file is not always the test: its arrival may be what broke things.
            before = self.probe(self.history[oldest + 1])
            good = oldest + 1 if before.verdict == "pass" else None
        if good is None and (old := [p for p in self.named if p not in self.overlay]):
            # The test may be younger than the bug, so older code gets today's version of it.
            self.progress(f"No older commit passes; trying them with today's {', '.join(old)}")
            self.overlay |= self._read(old)
            tried, self.probes = self.probes, {k: p for k, p in self.probes.items() if k is None}
            good = self._last_pass(len(self.history) - 1) if self._still_fails() else None
            if good is None:
                self.probes = tried
            else:
                self.warnings.append(
                    f"The test never passed in the version older commits have of it, so they were"
                    f" tested with today's {', '.join(old)}."
                )
        if good is None:
            return self._result("never_passed")
        return self._between(good, self._oldest_failure_after(good))

    def _still_fails(self) -> bool:
        return self.probe(self.head).verdict == "fail"

    def _same_test_since(self) -> int:
        """Index of the oldest commit that has every file the command names. Before it, the
        test fails because it is not there."""
        needed = [p for p in self.named if p not in self.overlay]
        low, high = 0, len(self.history) - 1
        if not needed:
            return high
        while low < high:
            mid = (low + high + 1) // 2
            if len(self.repo.tracked(self.history[mid].hash, needed)) == len(needed):
                low = mid
            else:
                high = mid - 1
        return low

    def _last_pass(self, oldest: int) -> int | None:
        """A commit where the test passes: where a session last saw it pass, else 1, 2, 4, …
        commits back, else between those."""
        offsets = []
        distance = 1
        while distance < oldest:
            offsets.append(distance)
            distance *= 2
        if oldest:
            offsets.append(oldest)
        hint = self._seen_passing() if offsets else None
        if hint is not None and 0 < hint <= oldest:
            offsets.insert(0, hint)
        for i in offsets:
            if self.probe(self.history[i]).verdict == "pass":
                return i
        for _ in range(MAX_GAP_PROBES):
            tried = sorted({0, *offsets})
            start, end = max(itertools.pairwise(tried), key=lambda g: g[1] - g[0], default=(0, 0))
            if end - start < 2:
                return None
            offsets.append(middle := (start + end) // 2)
            if self.probe(self.history[middle]).verdict == "pass":
                return middle
        return None

    def _oldest_failure_after(self, good: int) -> int:
        failed = [
            self.index[p.commit.hash]
            for p in self.probes.values()
            if p.commit and p.verdict == "fail" and self.index[p.commit.hash] < good
        ]
        return max(failed)

    def _seen_passing(self) -> int | None:
        """Index of the commit in place when a session last ran this command successfully.
        Only a place to start: what it shows is tested like everything else."""
        for summary, _, _ in self._summaries(datetime.min.replace(tzinfo=UTC)):
            run = load_run(self.settings, summary)
            passed = last_passed(run, self.args.test, self.root / self.folder)
            if passed is not None:
                return next((i for i, c in enumerate(self.history) if c.at <= passed), None)
        return None

    def _between(self, good: int, bad: int) -> WhyOutput:
        """`git bisect`, also through merged branches."""
        goods, culprit = [self.history[good].hash], self.history[bad].hash
        skipped: set[str] = set()
        while True:
            order = [h for h in self.repo.bisect_order(culprit, goods) if h != culprit]
            untested = [h for h in order if h not in skipped]
            if not order:
                break
            if not untested or len(skipped) >= MAX_SKIPS:
                candidates = [self.repo.commit(h) for h in [*order, culprit]]
                return self._result("inconclusive", candidates=candidates)
            middle = self.repo.commit(untested[0])
            verdict = self.probe(middle).verdict
            if verdict == "fail":
                culprit = middle.hash
            elif verdict == "pass":
                goods.append(middle.hash)
            else:
                skipped.add(middle.hash)
        last_good = max((self.repo.commit(h) for h in goods), key=lambda c: c.at)
        return self._result("found", culprit=self.repo.commit(culprit), last_good=last_good)

    # --------------------------------------------------------------- sessions

    def _summaries(self, since: datetime) -> list[tuple[RunSummary, str | None, Path]]:
        """This repository's sessions active after `since`, newest first, also from before
        the repository was moved and from its other worktrees."""
        mine = common_dir(self.root)
        moved = moved_repos(self.settings.home)
        places: dict[str, tuple[bool, str | None, Path]] = {}

        def place(cwd: str) -> tuple[bool, str | None, Path]:
            here = toplevel(Path(cwd))
            if here is not None:
                return common_dir(here) == mine, None, here
            now = Path(moved.get(cwd, self.root))
            same = now.is_dir() and common_dir(now) == mine
            return same and Path(cwd).name == self.root.name, str(self.root), Path(cwd)

        found = []
        for summary in list_runs(self.settings):
            if not summary.cwd or summary.ended_at is None or summary.ended_at < since:
                continue
            if summary.cwd not in places:
                places[summary.cwd] = place(summary.cwd)
            ours, repo, root = places[summary.cwd]
            if ours:
                found.append((summary, repo, root))
        return found

    def _suspects(self, files: set[str], since: datetime, until: datetime) -> list[_Session]:
        """Sessions that changed the culprit's files before it, best match first. A session
        whose folder is gone only has the project's name in common, so it comes last."""
        ranked = []
        for summary, repo, root in self._summaries(since):
            if summary.started_at and summary.started_at > until:
                continue
            run = load_run(self.settings, summary)
            matched: set[str] = set()
            latest = since
            for step in run.steps:
                at = step.ended_at or step.timestamp
                if not step.effects or at is None or not since <= at <= until:
                    continue
                paths = {relative_to_repo(e.path, root) for e in step.effects}
                if hits := {p for p in paths if p} & files:
                    matched |= hits
                    latest = max(latest, at)
            if matched:
                ranked.append((repo is None, len(matched), latest, _Session(run, repo, root)))
        ranked.sort(key=lambda r: r[:3], reverse=True)
        return [session for *_, session in ranked[:MAX_SESSIONS]]

    def _explain(
        self, files: list[str], since: datetime, until: datetime
    ) -> tuple[BisectOutput, str | None] | None:
        """The step that made the culprit change, when a session's log can show it."""
        self.progress("Looking for the agent session that made the change")
        checked = []
        for suspect in self._suspects(set(files), since, until):
            run = suspect.run
            name = f"{run.short_id or run.id} ({run.agent}: {(run.title or 'untitled')[:60]})"
            self.progress(f"Bisecting session {name}")
            args = BisectInput(
                run=run.id, test=self.args.test, setup=self.args.setup, runs=self.args.runs,
                timeout=self.args.timeout, repo=suspect.repo,
            )  # fmt: skip
            try:
                recon = load_reconstruction(run, self.settings, suspect.repo)
                search = SessionBisect(
                    args, run, recon, self.settings, self.progress,
                    extra=self.overlay, folder=self.folder,
                )  # fmt: skip
                out = search.search()
            except (OperationError, GitError):  # e.g. its base commit is gone
                checked.append(name)
                continue
            step = out.first_bad_step
            if step is not None:
                at = run.steps[step].ended_at or run.steps[step].timestamp
                changed = {v.path for v in recon.versions if v.step == step}
                if changed & set(files) and at is not None and at <= until:
                    return out, run.title
            checked.append(name)
        if checked:
            self.warnings.append(
                "Sessions changed the same files just before, but none could be confirmed as the"
                " cause: their logs do not show the test breaking, for example because a shell"
                f" command did it. They are {'; '.join(checked)}. See `steptrace show <id>"
                " --edits-only`."
            )
        return None

    # ---------------------------------------------------------------- results

    def _result(
        self,
        result: Literal["found", "passes_now", "never_passed", "inconclusive"],
        *,
        culprit: Commit | None = None,
        uncommitted: bool = False,
        last_good: Commit | None = None,
        candidates: list[Commit] | None = None,
    ) -> WhyOutput:
        out = WhyOutput(
            test=self.args.test,
            setup=self.args.setup,
            repo=str(self.root),
            workdir=str(self.clone.path),
            result=result,
            culprit=_info(culprit) if culprit else None,
            uncommitted=uncommitted,
            last_good=_info(last_good) if last_good else None,
            candidates=[_info(c) for c in candidates or []],
            probes=sorted(
                self.probes.values(),
                key=lambda p: p.commit.at.timestamp() if p.commit else float("inf"),
                reverse=True,
            ),
        )
        if uncommitted:
            out.files = self.changed
            out.diff = self.repo.diff(self.head.hash)[:MAX_DIFF]
        elif culprit is not None:
            parent = self.repo.parent(culprit.hash)
            out.files = self.repo.changes(parent, culprit.hash)
            out.diff = self.repo.diff(parent, culprit.hash)[:MAX_DIFF]
        if result == "found":
            until = datetime.now(UTC) if culprit is None else culprit.at + timedelta(minutes=1)
            since = until - SESSION_WINDOW
            if last_good is not None:
                since = min(since, last_good.at)
            if explained := self._explain(out.files, since, until):
                out.session, out.session_title = explained
        out.warnings = self._doubts(out) + self.warnings
        now = self.probes.get(None) or self.probes.get(self.head.hash)
        failing = failing_tests(now.output) if now and now.verdict == "fail" else set()
        out.report = commit_report(out, headline(out), sorted(failing), now.output if now else "")
        return out

    def _doubts(self, out: WhyOutput) -> list[str]:
        doubts = []
        now = self.probes.get(None) or self.probes.get(self.head.hash)
        if out.result == "never_passed" and now is not None:
            advice = missing_dependency(now.output, self.clone.path)
            if advice:
                doubts.append(advice)
            oldest = min((p.commit.at for p in out.probes if p.commit), default=None)
            if oldest:
                doubts.append(
                    f"The oldest commit tried is from {oldest:%Y-%m-%d}. Check that the command can"
                    " pass at all, and that what it needs is in git or installed by --setup."
                )
        if out.result == "passes_now":
            doubts.append(
                "It was run in a fresh clone. If it fails in your own folder, the cause is"
                " something git does not track: an ignored file, an installed dependency, a"
                " setting or a running service."
            )
        if out.result == "inconclusive":
            skipped = next((p for p in out.probes if p.verdict == "skip"), None)
            if skipped is not None:
                last = skipped.output.strip().splitlines()[-3:]
                doubts.append(
                    "Some states could not be tested (exit 125, a timeout, a failed --setup or a"
                    " missing dependency)" + (f", e.g.: {' / '.join(last)}" if last else ".")
                )
        flaky = [p for p in out.probes if p.flaky]
        if flaky:
            doubts.append("The test gave mixed results in some states; raise --runs to be sure.")
        if out.culprit is not None and now is not None:
            broke = next(
                (p for p in out.probes if p.commit and p.commit.hash == out.culprit.hash), None
            )
            then, today = failing_tests(broke.output if broke else ""), failing_tests(now.output)
            if then and today and not then & today:
                doubts.append(
                    f"The test fails differently in the culprit ({', '.join(sorted(then)[:2])})"
                    f" than now ({', '.join(sorted(today)[:2])}): it may have broken more than"
                    " once. Use a command that runs only the failing test."
                )
        return doubts


def headline(out: WhyOutput) -> str:
    if out.result == "passes_now":
        return "The test passes on the code as it is now."
    if out.result == "never_passed":
        return f"The test fails now and in every older commit tried ({len(out.probes)} states)."
    if out.result == "inconclusive":
        if out.candidates:
            return f"Inconclusive: one of {len(out.candidates)} commits broke it."
        return "Inconclusive: the test could not be run on the current code."
    where = (
        "a change that is not committed yet"
        if out.culprit is None
        else f"commit {out.culprit.hash[:8]} ({out.culprit.at:%Y-%m-%d}): {out.culprit.subject}"
    )
    if out.session is None:
        return f"Broken by {where}"
    agent = out.session.run_id.partition(":")[0]
    return f"Broken by step #{out.session.first_bad_step} of a {agent} session, in {where}"


def _why(args: WhyInput, progress: Progress) -> WhyOutput:
    if not args.test.strip():
        raise OperationError(
            "Give a command that fails, e.g. steptrace why 'pytest tests/test_a.py'."
        )
    try:
        return _Why(args, Settings.from_env(), progress).search()
    except GitError as exc:
        raise OperationError(f"git could not read the repository: {exc}") from exc


def _render(out: WhyOutput) -> RenderableType:
    style = {"found": "bold red", "passes_now": "bold green"}.get(out.result, "bold yellow")
    parts: list[RenderableType] = [Text(headline(out), style=style)]
    if out.last_good:
        good = out.last_good
        parts.append(
            Text(f"Last good: {good.hash[:8]} ({good.at:%Y-%m-%d}): {good.subject}", style="green")
        )
    if out.session is not None:
        if out.session_title:
            parts.append(Text.assemble(("Session: ", "bold"), out.session_title[:200]))
        parts.append(render_bisect(out.session))
    elif out.diff:
        parts.append(Syntax(out.diff[:12_000], "diff", word_wrap=True))
    parts.extend(Text(f"  {c.hash[:8]} {c.subject}") for c in out.candidates[:20])
    table = Table(box=None, header_style="bold", pad_edge=False)
    for col in ("commit", "date", "result", "subject"):
        table.add_column(col)
    for p in out.probes:
        table.add_row(
            p.commit.hash[:8] if p.commit else "now",
            f"{p.commit.at:%Y-%m-%d}" if p.commit else "",
            Text(p.verdict, style={"pass": "green", "fail": "red"}.get(p.verdict, "yellow")),
            (p.commit.subject[:70] if p.commit else "uncommitted changes included")
            + (" (cached)" if p.cached else ""),
        )
    parts.append(table)
    parts.extend(Text(f"⚠ {w}", style="yellow") for w in out.warnings)
    return Group(*parts)


OPERATIONS: list[AnyOperation] = [
    erase(
        Operation(
            name="why",
            summary="Find what broke a test that used to pass: the commit, and the agent's step.",
            input_model=WhyInput,
            output_model=WhyOutput,
            run=_why,
            render=_render,
            markdown=lambda out: out.report,
            long_running=True,
        )
    )
]
