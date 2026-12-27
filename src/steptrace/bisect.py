"""bisect: find the first step of a session after which a test fails.

Only steps that change files can change a test's outcome, so the search runs over the
file states between them: state 0 is the base commit, state k is right after the k-th
file-changing step. Each state is materialized in one reused clone (only the files that
differ are rewritten), the test runs there, and results are cached per state and command,
so repeating or refining a bisect costs nothing.
"""

import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NamedTuple, Protocol, cast
from urllib.parse import urlsplit
from urllib.request import url2pathname

from pydantic import BaseModel, Field
from rich.console import Group, RenderableType
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from steptrace.adapters.base import StepDetail
from steptrace.blobs import BlobStore
from steptrace.gitrepo import Repo
from steptrace.model import Run
from steptrace.operations import (
    CHOICES,
    POSITIONAL,
    AnyOperation,
    Operation,
    OperationError,
    Progress,
    erase,
)
from steptrace.reconstruct import WRITES, FileVersion, Reconstruction, load_reconstruction
from steptrace.redact import shell_path, shown_path
from steptrace.report import markdown_report
from steptrace.run_ops import RUN_HELP
from steptrace.state_ops import REPO_HELP
from steptrace.store import ADAPTERS, Settings, inside, load_run, resolve, safe_name

SKIP_EXIT = 125
"""Exit code meaning "cannot test this state", as in `git bisect run`."""
OUTPUT_TAIL = 4000
MAX_PASS_PROBES = 8
"""States tried in search of one that passes, when the test fails at the base commit."""
MARKER = "steptrace-bisect.json"
CACHE_VERSION = 2
"""Part of every cache key; raise it when earlier verdicts can no longer be trusted."""

type Verdict = Literal["pass", "fail", "skip"]
VERDICTS: tuple[Verdict, ...] = ("pass", "fail", "skip")


class TestSettings(Protocol):
    """How to run the test; `bisect` and `why` both take these."""

    @property
    def test(self) -> str: ...
    @property
    def setup(self) -> str | None: ...
    @property
    def runs(self) -> int: ...
    @property
    def timeout(self) -> int: ...


class BisectInput(BaseModel):
    run: str = Field(
        default="latest",
        description=RUN_HELP,
        json_schema_extra={POSITIONAL: True, CHOICES: "runs"},
    )
    test: str = Field(
        description="Shell command run in the rebuilt repository: exit 0 = good, 125 = skip,"
        " anything else = bad. `steptrace tests <id>` suggests some.",
        json_schema_extra={CHOICES: "tests"},
    )
    setup: str | None = Field(
        default=None, description="Shell command run before the test in each state (e.g. uv sync)."
    )
    runs: int = Field(default=1, ge=1, le=20, description="Runs per state; the majority wins.")
    timeout: int = Field(
        default=300, ge=1, description="Seconds per run; a timeout counts as skip."
    )
    linear: bool = Field(
        default=False, description="Test every state and report every change, not just the first."
    )
    repo: str | None = Field(default=None, description=REPO_HELP)


class Probe(BaseModel):
    state: int
    step: int | None
    """The file-changing step this state follows; None for the base commit."""
    verdict: Verdict
    outcomes: list[Verdict]
    flaky: bool = False
    seconds: float = 0
    cached: bool = False
    output: str = ""
    """The end of the last run's combined output."""
    inexact: list[str] = Field(default_factory=list)
    """Files whose content here is unknown; their last known content was used."""


class Transition(BaseModel):
    kind: Literal["broke", "fixed"]
    after_step: int | None
    at_step: int


class StepNote(BaseModel):
    index: int
    kind: str
    text: str


class BisectOutput(BaseModel):
    run_id: str
    test: str
    setup: str | None
    repo: str
    base_commit: str
    workdir: str
    result: Literal["found", "no_failure", "fails_at_start", "inconclusive"]
    first_bad_step: int | None = None
    last_good_step: int | None = None
    candidates: list[int] = Field(default_factory=list)
    """When skips leave a range: the file-changing steps that could be first bad."""
    transitions: list[Transition] = Field(default_factory=list)
    probes: list[Probe]
    culprit: StepDetail | None = None
    context: list[StepNote] = Field(default_factory=list)
    """The prompt and the agent's words leading up to the first bad step."""
    warnings: list[str] = Field(default_factory=list)
    report: str = ""
    """The result as Markdown, for an issue or for the agent that has to fix it."""


@dataclass(frozen=True)
class State:
    index: int
    step: int | None
    files: dict[str, FileVersion | None]
    """Every file the session touches: the version written here, or None = as in base.

    A file whose content is unknown here holds its last known version instead: closer to
    the truth than the base commit, which would undo the agent's earlier work on it.
    """
    inexact: frozenset[str] = frozenset()
    """Files whose content is unknown here."""

    def signature(self) -> str:
        parts = []
        for path, v in sorted(self.files.items()):
            content = "base" if v is None else v.blob or "deleted"
            mark = "~" if path in self.inexact else ""
            parts.append(f"{path}\0{mark}{content}")
        return hashlib.sha256("\n".join(parts).encode()).hexdigest()


def build_states(recon: Reconstruction) -> list[State]:
    paths = sorted({v.path for v in recon.versions})
    current: dict[str, FileVersion | None] = dict.fromkeys(paths)
    inexact: set[str] = set()
    states = [State(0, None, dict(current))]
    by_step: dict[int, list[FileVersion]] = {}
    for version in recon.versions:
        by_step.setdefault(version.step, []).append(version)
    for step in sorted(by_step):
        for version in by_step[step]:
            if version.known:
                current[version.path] = version
                inexact.discard(version.path)
            else:
                inexact.add(version.path)
        states.append(State(len(states), step, dict(current), frozenset(inexact)))
    return states


_FAILURE = re.compile(
    r"^(?:FAILED|ERROR) ([^\s(]\S*)"  # pytest; not unittest's "FAILED (failures=1)"
    r"|^(?:FAIL|ERROR): (\S+ \([\w.]+\))"  # unittest
    r"|^not ok \d+ - (.+)$"  # TAP: node --test, prove
    "|^\\s*(?:FAIL|\u00d7|\u2717|\u2715|\u2716) (?!failing tests:)(.+)$"  # jest, vitest, node
    r"|^\s*--- FAIL: (\S+)"  # go test
    r"|^test (\S+)(?: - .+)? \.\.\. FAILED$"  # cargo test
    r"|^\[ERROR\] {2,}([\w$.>]+)(?::\d+| \u00bb)"  # Maven
    r"|^(\S.* > .+) FAILED$"  # Gradle
    r"|^\s*Failed (\S.*?) \[[^\]]+\]$"  # dotnet test
    r"|^rspec \S+ # (.+)$"  # RSpec
    r"|^\d+\) (\S+::\S+)"  # PHPUnit
    r"|^Test Case '(.+)' failed",  # XCTest
    re.MULTILINE,
)
_DURATION = re.compile(r"\s+\(?\d+(?:\.\d+)?\s?m?s\)?$")


def failing_tests(output: str) -> set[str]:
    """Names of the failing tests a common runner printed; empty when none are recognised."""
    names = (next(g for g in m.groups() if g) for m in _FAILURE.finditer(output))
    return {_DURATION.sub("", name.strip()) for name in names}


_MISSING = re.compile(
    r"^.*(?:command not found|: not found$|is not recognized as an internal"
    r"|Cannot find (?:module|package) '(?!\.)|No module named|cannot load such file"
    r"|autoload\.php).*$",
    re.MULTILINE,
)
_INSTALL = (
    ("pnpm-lock.yaml", "pnpm install --frozen-lockfile"),
    ("yarn.lock", "yarn install"),
    ("bun.lock", "bun install"),
    ("bun.lockb", "bun install"),
    ("package-lock.json", "npm ci"),
    ("package.json", "npm install"),
    ("composer.json", "composer install"),
    ("Gemfile", "bundle install"),
)


def missing_dependency(output: str, folder: Path) -> str | None:
    """Advice when a test failed because a tool or package is absent from the clone."""
    found = _MISSING.search(output)
    if found is None:
        return None
    install = next((command for name, command in _INSTALL if (folder / name).is_file()), None)
    example = f", e.g. --setup '{install}'" if install else ""
    return (
        f"The test may not have run at all: {found.group(0).strip()[:200]!r}. Bisect uses a fresh"
        f" clone without installed dependencies; install them with --setup{example}."
    )


def editable_sources(command: str, repo: Path, clone: Path) -> list[Path]:
    """The clone's counterparts of source folders that a virtualenv in `command` links to.

    A project installed in its own virtualenv in editable mode is imported from the real
    repository, so without these on PYTHONPATH every state would test the same code. The
    virtualenv is found by path, or on PATH when it is activated.
    """
    try:
        words = shlex.split(command)
    except ValueError:
        return []
    repo = repo.resolve()
    sources: dict[Path, None] = {}
    programs = [word if "/" in word else shutil.which(word) for word in words]
    for venv in {Path(program).parent.parent for program in programs if program}:
        if not venv.is_absolute() or not (venv / "pyvenv.cfg").is_file():
            continue
        for site in (*venv.glob("lib/python*/site-packages"), venv / "Lib" / "site-packages"):
            for link in sorted(site.glob("*.pth")):
                for line in link.read_text(encoding="utf-8", errors="replace").splitlines():
                    if line.strip() and not line.startswith(("import ", "import\t")):
                        sources[Path(line.strip())] = None
            for record in sorted(site.glob("*.dist-info/direct_url.json")):
                origin = json.loads(record.read_text(encoding="utf-8"))
                if origin.get("dir_info", {}).get("editable"):
                    project = Path(url2pathname(urlsplit(origin["url"]).path))
                    sources[project / "src" if (project / "src").is_dir() else project] = None
    inside_repo = [s.resolve() for s in sources if s.is_absolute()]
    return list(
        dict.fromkeys(clone / s.relative_to(repo) for s in inside_repo if s.is_relative_to(repo))
    )


def verdict_of(outcomes: list[Verdict]) -> tuple[Verdict, bool]:
    """Majority of pass/fail (skips abstain); a tie or all skips is a skip."""
    counts = Counter(outcomes)
    flaky = counts["pass"] > 0 and counts["fail"] > 0
    if counts["pass"] > counts["fail"]:
        return "pass", flaky
    if counts["fail"] > counts["pass"]:
        return "fail", flaky
    return "skip", flaky


class ExtraFile(NamedTuple):
    """A file from the user's working tree to put into a clone, as it was when read."""

    data: bytes
    mode: int


def digest_of(extra: Mapping[str, ExtraFile | None]) -> str:
    digest = hashlib.sha256()
    for path, file in sorted(extra.items()):
        content = hashlib.sha256(file.data).hexdigest() if file else "deleted"
        digest.update(f"{path}\0{content}\n".encode(errors="surrogateescape"))
    return digest.hexdigest()


class Clone:
    """A clone of the user's repository that steptrace may change and run tests in."""

    def __init__(self, path: Path, repo: Repo, commit: str, note: dict[str, str]) -> None:
        self.path = path
        self.clone = Repo(path)
        marker = path / ".git" / MARKER
        self.used_at = time.time() if path.exists() else 0.0
        """When a command last ran here; an earlier bisect may have just finished."""
        if path.exists() and not marker.is_file():
            raise OperationError(f"{path} exists and was not created by steptrace bisect.")
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            repo.clone_at(path, commit)
            marker.write_text(json.dumps(note), encoding="utf-8")

    def _target(self, path: str) -> Path:
        target = self.path / path
        if not inside(self.path, target):
            raise OperationError(
                f"{path} resolves outside the bisect clone (a symlinked folder); "
                "refusing to write there."
            )
        return target

    def place(self, extra: Mapping[str, ExtraFile | None]) -> None:
        for path, file in extra.items():
            target = self._target(path)
            if file is None:
                target.unlink(missing_ok=True)
            elif not target.is_file() or target.read_bytes() != file.data:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(file.data)
                target.chmod(file.mode)
                self._stamp(target)

    def _wait_for_new_second(self) -> None:
        """Lets files written now get a later whole second than anything built before.

        Python's bytecode cache and older makes compare timestamps in whole seconds, so a
        change within the same second would leave the previous state's build in use.
        """
        remaining = int(self.used_at) + 1 - time.time()
        if remaining > 0:
            time.sleep(remaining)

    def _stamp(self, target: Path) -> None:
        """Keeps that promise when the system clock was set back, or the file system's
        clock runs a little behind."""
        earliest = int(self.used_at) + 1
        if self.used_at and target.is_file() and target.stat().st_mtime < earliest:
            os.utime(target, (earliest, earliest))


class Workdir(Clone):
    """One clone at the base commit, switched between states by rewriting touched files."""

    def __init__(
        self,
        path: Path,
        repo: Repo,
        recon: Reconstruction,
        blobs: BlobStore,
        extra: Mapping[str, ExtraFile] | None = None,
    ) -> None:
        note = {"run": recon.run_id, "base": recon.base_commit}
        super().__init__(path, repo, recon.base_commit, note)
        self.blobs = blobs
        self.base_commit = recon.base_commit
        self.extra = extra or {}
        """Files that stay the same in every state, whatever the session did to them."""
        paths = sorted({v.path for v in recon.versions})
        self.base = repo.read_files(recon.base_commit, paths)
        self.current: str | None = None

    def switch(self, state: State) -> None:
        """Writes `state`'s files.

        Tracked files the session never touches are reset too, in case an earlier test
        run (a formatter, a code generator) changed them.
        """
        self._wait_for_new_second()
        stray = [
            p for p in self.clone.modified_paths() if p not in state.files and p not in self.extra
        ]
        if stray:
            self.clone.restore(self.base_commit, stray)
            for path in stray:
                self._stamp(self.path / path)
        for path, version in state.files.items():
            target = self._target(path)
            if path in self.extra:
                continue
            if version is None:
                content = self.base.get(path)
            elif version.blob is None:
                content = None
            else:
                content = self.blobs.get(version.blob).encode()
            if content is None:
                target.unlink(missing_ok=True)
            elif not target.is_file() or target.read_bytes() != content:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
                self._stamp(target)
        self.place(self.extra)
        self.current = state.signature()


def _git_bash() -> str | None:
    """Git for Windows' bash: agents write bash, and Claude Code on Windows runs its shell
    commands in it too. `CLAUDE_CODE_GIT_BASH_PATH` is Claude Code's own setting for it."""
    configured = os.environ.get("CLAUDE_CODE_GIT_BASH_PATH")
    if configured and Path(configured).is_file():
        return configured
    git = shutil.which("git")  # …\Git\cmd\git.exe; bash is …\Git\bin\bash.exe
    if git is None:
        return None
    bash = Path(git).resolve().parents[1] / "bin" / "bash.exe"
    return str(bash) if bash.is_file() else None


def _shell(
    command: str, cwd: Path, timeout: int, env: dict[str, str] | None = None
) -> tuple[int | None, str, float]:
    """Runs a shell command; on timeout kills it with all its children and returns None.

    Killing only the shell would leave children (a test server, `sleep`) holding the
    output pipe open, and the run would hang until they exit. The shell is sh on macOS and
    Linux, and Git Bash on Windows when installed (cmd.exe otherwise).
    """
    started = time.monotonic()
    # The command is the user's own, as with `git bisect run`.
    if sys.platform == "win32":
        bash = _git_bash()
        proc = subprocess.Popen(  # noqa: S603
            [bash, "-c", command] if bash else command,
            shell=bash is None,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    else:
        proc = subprocess.Popen(  # noqa: S602
            command,
            shell=True,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    try:
        out, _ = proc.communicate(timeout=timeout)
        code: int | None = proc.returncode
    except subprocess.TimeoutExpired:
        if sys.platform == "win32":
            # taskkill ships with Windows; /T ends the command's children too.
            subprocess.run(  # noqa: S603
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],  # noqa: S607
                capture_output=True,
                check=False,
            )
        else:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        out, _ = proc.communicate()
        code = None
    return code, out.decode(errors="replace")[-OUTPUT_TAIL:], time.monotonic() - started


class Outcome(NamedTuple):
    verdict: Verdict
    outcomes: list[Verdict]
    flaky: bool
    seconds: float
    output: str


def run_test(args: TestSettings, cwd: Path, env: dict[str, str] | None) -> Outcome:
    """Runs the setup command and the test in one state of the code."""
    outcomes: list[Verdict] = []
    output = ""
    total = 0.0
    if args.setup:
        code, output, seconds = _shell(args.setup, cwd, args.timeout, env)
        total += seconds
        if code != 0:
            reason = "timed out" if code is None else f"exited {code}"
            skips: list[Verdict] = ["skip"] * args.runs
            return Outcome("skip", skips, False, total, f"setup {reason}\n{output}")
    for _ in range(args.runs):
        code, output, seconds = _shell(args.test, cwd, args.timeout, env)
        total += seconds
        outcomes.append(
            "skip" if code is None or code == SKIP_EXIT else "pass" if code == 0 else "fail"
        )
    verdict, flaky = verdict_of(outcomes)
    return Outcome(verdict, outcomes, flaky, round(total, 2), output)


def clone_environment(command: str, repo: Path, clone: Path) -> dict[str, str] | None:
    """The environment that makes `command` test the clone's code; None for the current one."""
    sources = editable_sources(command, repo, clone)
    if not sources:
        return None
    inherited = os.environ.get("PYTHONPATH")
    paths = [str(s) for s in sources] + ([inherited] if inherited else [])
    return {**os.environ, "PYTHONPATH": os.pathsep.join(paths)}


class OutcomeCache:
    """Test outcomes per (command, setup, state) for one session."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded = {}
        self.data: dict[str, dict[str, Any]] = loaded if isinstance(loaded, dict) else {}

    def get(self, key: str) -> tuple[list[Verdict], str] | None:
        entry = self.data.get(key)
        if not isinstance(entry, dict):
            return None
        outcomes = [cast(Verdict, o) for o in entry.get("outcomes", []) if o in VERDICTS]
        return outcomes, str(entry.get("output", ""))

    def put(self, key: str, value: dict[str, Any]) -> None:
        self.data[key] = value
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data), encoding="utf-8")
        tmp.replace(self.path)


class SessionBisect:
    def __init__(
        self,
        args: BisectInput,
        run: Run,
        recon: Reconstruction,
        settings: Settings,
        progress: Progress,
        *,
        extra: Mapping[str, ExtraFile] | None = None,
        folder: str | None = None,
    ) -> None:
        """`extra` files are the same in every state. `folder`, relative to the repository,
        is where the test runs instead of where the agent ran."""
        self.args = args
        self.run = run
        self.recon = recon
        self.progress = progress
        self.states = build_states(recon)
        # Extra files get a clone of their own, so none is left behind for other bisects.
        self.variant = [digest_of(extra)] if extra else []
        where = ":".join([recon.base_commit, recon.repo, *self.variant])
        key = hashlib.sha256(where.encode()).hexdigest()[:12]
        short = safe_name(run.short_id or run.session_id[:12])
        self.workdir = Workdir(
            settings.home / "bisect" / f"{short}-{key}",
            Repo(Path(recon.repo)),
            recon,
            BlobStore(settings.home / "blobs"),
            extra,
        )
        if folder is None:
            self.cwd = self._test_cwd()
        else:
            self.variant.append(folder)
            chosen = self.workdir.path / folder
            self.cwd = chosen if chosen.is_dir() else self.workdir.path
        self.env = clone_environment(args.test, Path(recon.repo), self.workdir.path)
        self.cache = OutcomeCache(
            settings.home / "cache" / "bisect" / f"{run.agent}-{safe_name(run.session_id)}.json"
        )
        self.probes: dict[int, Probe] = {}

    def _test_cwd(self) -> Path:
        """Run where the agent ran: the session cwd's place inside the repository."""
        if not self.run.cwd:
            return self.workdir.path
        # A moved repository was located by the cwd's own name, so the cwd is its root.
        moved = self.recon.located_by != "session cwd"
        old_root = Path(self.run.cwd) if moved else Path(self.recon.repo)
        try:
            rel = Path(self.run.cwd).relative_to(old_root)
        except ValueError:
            return self.workdir.path
        candidate = self.workdir.path / rel
        return candidate if candidate.is_dir() else self.workdir.path

    def probe(self, i: int) -> Probe:
        if i in self.probes:
            return self.probes[i]
        state = self.states[i]
        where = "base commit" if state.step is None else f"step #{state.step}"
        key = hashlib.sha256(
            json.dumps(
                [CACHE_VERSION, self.args.test, self.args.setup, state.signature(), *self.variant]
            ).encode()
        ).hexdigest()
        cached = self.cache.get(key)
        if cached is not None and len(cached[0]) >= self.args.runs:
            outcomes = cached[0][: self.args.runs]
            verdict, flaky = verdict_of(outcomes)
            probe = Probe(
                state=i, step=state.step, verdict=verdict, outcomes=outcomes, flaky=flaky,
                cached=True, output=cached[1],
            )  # fmt: skip
        else:
            self.progress(
                f"Testing state after {where}", data={"step": state.step, "phase": "testing"}
            )
            self.workdir.switch(state)
            outcome = run_test(self.args, self.cwd, self.env)
            probe = Probe(state=i, step=state.step, **outcome._asdict())
            self.workdir.used_at = max(self.workdir.used_at, time.time())
            self.cache.put(key, {"outcomes": probe.outcomes, "output": probe.output})
        probe.inexact = sorted(state.inexact)
        self.progress(
            f"{where}: {probe.verdict}" + (" (flaky)" if probe.flaky else ""),
            data={"step": state.step, "verdict": probe.verdict, "phase": "tested"},
        )
        self.probes[i] = probe
        return probe

    def search(self) -> BisectOutput:
        last = len(self.states) - 1
        if last == 0:
            raise OperationError(f"{self.run.id} changes no files inside the repository.")
        if self.args.linear:
            for i in range(last + 1):
                self.probe(i)
            return self._linear(last)
        start, end = self.probe(0), self.probe(last)
        good, bad = 0, last
        if start.verdict == "fail":
            passing = self._later_pass(last) if end.verdict == "fail" else None
            if passing is None:
                return self._result("fails_at_start")
            good = passing
        elif end.verdict == "pass":
            return self._result("no_failure")
        elif "skip" in (start.verdict, end.verdict):
            return self._result("inconclusive", candidates=self._steps(1, last))
        while bad - good > 1:
            verdict = self._probe_around(good, bad)
            if verdict is None:
                return self._result(
                    "inconclusive", good=good, candidates=self._steps(good + 1, bad)
                )
            index, outcome = verdict
            if outcome == "pass":
                good = index
            else:
                bad = index
        return self._result("found", good=good, bad=bad)

    def _later_pass(self, last: int) -> int | None:
        """A state where a test that fails at the base commit passes, spread over the session.

        A test the session added, or a test of code it added, cannot pass any earlier.
        """
        tried = 0
        parts = 2
        while parts <= 2 * last and tried < MAX_PASS_PROBES:
            # Halves, then quarters, … later states first: the test exists there.
            for k in range(parts - 1, 0, -2):
                i = last * k // parts
                if i in self.probes or tried == MAX_PASS_PROBES:
                    continue
                tried += 1
                if self.probe(i).verdict == "pass":
                    return i
            parts *= 2
        return None

    def _probe_around(self, good: int, bad: int) -> tuple[int, Verdict] | None:
        """Tests the middle of (good, bad); on skip, the nearest untested states instead."""
        mid = (good + bad) // 2
        order = sorted(range(good + 1, bad), key=lambda i: (abs(i - mid), i))
        for i in order:
            verdict = self.probe(i).verdict
            if verdict != "skip":
                return i, verdict
        return None

    def _steps(self, lo: int, hi: int) -> list[int]:
        return [s for i in range(lo, hi + 1) if (s := self.states[i].step) is not None]

    def _linear(self, last: int) -> BisectOutput:
        transitions: list[Transition] = []
        previous: Probe | None = None
        for i in range(last + 1):
            probe = self.probes[i]
            if probe.verdict == "skip":
                continue
            if (
                previous is not None
                and previous.verdict != probe.verdict
                and probe.step is not None
            ):
                kind: Literal["broke", "fixed"] = "broke" if probe.verdict == "fail" else "fixed"
                transitions.append(
                    Transition(kind=kind, after_step=previous.step, at_step=probe.step)
                )
            previous = probe
        broke = [t for t in transitions if t.kind == "broke"]
        if self.probes[0].verdict == "fail" and (self.probes[last].verdict != "fail" or not broke):
            return self._result("fails_at_start", transitions=transitions)
        if not broke:
            return self._result("no_failure", transitions=transitions)
        # When the session ends failing, the break that matters is the one never fixed.
        culprit = broke[-1] if self.probes[last].verdict == "fail" else broke[0]
        good = next(i for i, s in enumerate(self.states) if s.step == culprit.after_step)
        bad = next(i for i, s in enumerate(self.states) if s.step == culprit.at_step)
        return self._result("found", good=good, bad=bad, transitions=transitions)

    def _result(
        self,
        result: Literal["found", "no_failure", "fails_at_start", "inconclusive"],
        *,
        good: int | None = None,
        bad: int | None = None,
        candidates: list[int] | None = None,
        transitions: list[Transition] | None = None,
    ) -> BisectOutput:
        out = BisectOutput(
            run_id=self.run.id,
            test=self.args.test,
            setup=self.args.setup,
            repo=self.recon.repo,
            base_commit=self.recon.base_commit,
            workdir=str(self.workdir.path),
            result=result,
            probes=sorted(self.probes.values(), key=lambda p: p.state),
            candidates=candidates or [],
            transitions=transitions or [],
        )
        if good is not None:
            out.last_good_step = self.states[good].step
        if bad is not None:
            step = self._change_step(bad)
            out.first_bad_step = step
            out.culprit = ADAPTERS[self.run.agent].detail(self.run, self.run.steps[step])
            out.context = self._context(step)
        out.warnings = self._warnings(good, bad, result)
        failing = failing_tests(self.probes[bad].output) if bad is not None else set()
        out.report = markdown_report(
            out,
            agent=self.run.agent,
            cwd=self.run.cwd,
            failing=sorted(failing),
            headline=_headline(out),
        )
        return out

    def _writes(self, index: int) -> bool:
        """Whether an opaque step's full command writes files (read-only commands don't)."""
        value = ADAPTERS[self.run.agent].detail(self.run, self.run.steps[index]).input
        return bool(WRITES.search(value if isinstance(value, str) else json.dumps(value)))

    def _change_step(self, i: int) -> int:
        """The file-changing step of a state; only the base (state 0) has none."""
        step = self.states[i].step
        if step is None:
            raise ValueError("state 0 is the base commit, not a step")
        return step

    def _context(self, step: int) -> list[StepNote]:
        """The prompt in effect and the agent's last words before the culprit."""
        adapter = ADAPTERS[self.run.agent]
        notes: list[StepNote] = []
        target = self.run.steps[step]
        if target.parent is not None:  # Codex: the tool call that made the change
            call = self.run.steps[target.parent]
            notes.append(StepNote(index=call.index, kind=f"tool {call.tool}", text=call.summary))
        wanted = {"user": 1, "assistant": 1, "reasoning": 1}
        for s in reversed(self.run.steps[:step]):
            if wanted.get(s.kind, 0) > 0:
                wanted[s.kind] -= 1
                full = adapter.detail(self.run, s).input
                text = full if isinstance(full, str) and full else s.summary
                notes.append(StepNote(index=s.index, kind=s.kind, text=text[:2000]))
            if not any(wanted.values()):
                break
        return sorted(notes, key=lambda n: n.index)

    def _warnings(self, good: int | None, bad: int | None, result: str) -> list[str]:
        warnings = []
        if result == "fails_at_start":
            advice = missing_dependency(self.probes[0].output, self.cwd)
            if advice:
                warnings.append(advice)
            elif not self.args.linear and self.probes[len(self.states) - 1].verdict == "fail":
                warnings.append(
                    "It failed in every state tried. If the session added the test, --linear"
                    " looks in all of them for one where it passes."
                )
        if result == "found" and self.probes[0].verdict == "fail":
            warnings.append(
                "The test also fails at the base commit and starts to pass during the session,"
                " which is normal if the session added it or the code it tests."
            )
        flaky = [p for p in self.probes.values() if p.flaky]
        if flaky:
            where = ", ".join("base" if p.step is None else f"#{p.step}" for p in flaky)
            warnings.append(f"The test gave mixed results at {where}; raise --runs to be sure.")
        if bad is not None:
            warnings.extend(self._rebuild_warnings(good, bad))
        inexact = sorted({path for p in self.probes.values() for path in p.inexact})
        if inexact:
            warnings.append(
                "Some files could not be rebuilt exactly in the tested states, so their last"
                " known content was used: " + ", ".join(inexact)
            )
        if good is not None and bad is not None:
            lo = self.states[good].step
            hi = self._change_step(bad)
            between = [
                f
                for f in self.recon.steps
                if (lo is None or f.index > lo) and f.index < hi and f.status != "ok"
            ]
            uncertain = [f for f in between if f.status in ("uncertain", "mismatch")]
            writing = [f for f in between if f.status == "opaque" and self._writes(f.index)]
            if uncertain:
                shown = ", ".join(f"#{f.index}" for f in uncertain[:6])
                warnings.append(
                    f"Steps between the last good and first bad state changed files without a"
                    f" full record ({shown}); the real cause may be one of them."
                )
            elif writing:
                shown = ", ".join(f"#{f.index}" for f in writing[:6])
                more = " …" if len(writing) > 6 else ""
                warnings.append(
                    f"{len(writing)} step(s) in between ran commands that write files"
                    f" ({shown}{more}); if the test depends on what they did, the culprit may"
                    " be one of them."
                )
        if result == "inconclusive":
            failed = next((p for p in self.probes.values() if p.output.startswith("setup ")), None)
            if failed is None:
                reason = "Every state in the remaining range was skipped (exit 125 or timeout)."
            else:
                # The reason, and the last lines of what the setup command printed.
                status, *lines = failed.output.strip().splitlines()
                reason = " / ".join([f"The --setup command failed ({status})", *lines[-3:]])
            warnings.append(reason)
        return warnings

    def _rebuild_warnings(self, good: int | None, bad: int) -> list[str]:
        """Doubts about whether the first bad state's failure is the session's real one."""
        warnings = []
        step = self._change_step(bad)
        # Even a file already inexact before the break counts: the culprit may call into it.
        inexact_at_bad = self.states[bad].inexact
        if inexact_at_bad:
            warnings.append(
                f"At #{step} {', '.join(sorted(inexact_at_bad))} could not be rebuilt exactly"
                " (unlogged commands changed them), so the failure may come from the rebuild,"
                " not the agent."
            )
        last = len(self.states) - 1
        end = self.probes.get(last)
        if end is None or end.verdict != "fail" or bad == last:
            return warnings
        if self.states[last].inexact - inexact_at_bad:
            warnings.append(
                "The session's final state could not be rebuilt exactly"
                f" ({', '.join(sorted(self.states[last].inexact))}); the failure there may come"
                " from the rebuild."
            )
        at_bad, at_end = failing_tests(self.probes[bad].output), failing_tests(end.output)
        if at_bad and at_end and not at_bad & at_end:
            warnings.append(
                f"The test fails differently at #{step} ({', '.join(sorted(at_bad)[:2])}) than at"
                f" the end ({', '.join(sorted(at_end)[:2])}): the session may have broken it more"
                " than once. --linear shows every break and fix."
            )
        return warnings


def _bisect(args: BisectInput, progress: Progress) -> BisectOutput:
    if not args.test.strip():
        raise OperationError("Give a test command, e.g. --test 'uv run pytest -x'.")
    settings = Settings.from_env()
    run = load_run(settings, resolve(settings, args.run))
    progress("Rebuilding files from the log")
    recon = load_reconstruction(run, settings, args.repo)
    return SessionBisect(args, run, recon, settings, progress).search()


def _headline(out: BisectOutput) -> str:
    return {
        "found": f"First bad step: #{out.first_bad_step}"
        + (
            f" (last good: #{out.last_good_step})"
            if out.last_good_step is not None
            else " (last good: base)"
        ),
        "no_failure": "The test passes at the end of the session; nothing to bisect.",
        "fails_at_start": "The test already fails at the base commit, before the agent's changes.",
        "inconclusive": "Inconclusive: skipped states hide the first bad step"
        + (
            f"; it is one of {', '.join(f'#{c}' for c in out.candidates)}"
            if out.candidates
            else "."
        ),
    }[out.result]


def render_bisect(out: BisectOutput) -> RenderableType:
    style = {"found": "bold red", "no_failure": "bold green", "fails_at_start": "bold yellow"}
    tested = sum(not p.cached for p in out.probes)
    parts: list[RenderableType] = [
        Text(_headline(out), style=style.get(out.result, "bold yellow")),
        Text(
            f"{len(out.probes)} states tested ({tested} new, {len(out.probes) - tested} cached) in"
            f" {shown_path(out.workdir)}",
            style="dim",
        ),
    ]
    if out.transitions:
        parts.append(
            Text("Changes: " + ", ".join(f"{t.kind} at #{t.at_step}" for t in out.transitions))
        )
    for note in out.context:
        parts.append(Text.assemble((f"#{note.index} {note.kind}: ", "bold"), note.text[:400]))
    if out.culprit:
        for diff in out.culprit.diffs:
            parts.append(Text(f"{diff.op} {shown_path(diff.path)}", style="bold magenta"))
            if diff.diff:
                parts.append(Syntax(diff.diff, "diff", word_wrap=True))
    table = Table(box=None, header_style="bold", pad_edge=False)
    for col in ("state", "after", "result", "runs"):
        table.add_column(col)
    for p in out.probes:
        table.add_row(
            str(p.state),
            "base" if p.step is None else f"#{p.step}",
            Text(p.verdict, style={"pass": "green", "fail": "red"}.get(p.verdict, "yellow")),
            " ".join(p.outcomes)
            + (" (cached)" if p.cached else "")
            + (f" ~{len(p.inexact)} inexact" if p.inexact else ""),
        )
    parts.append(table)
    parts.extend(Text(f"⚠ {w}", style="yellow") for w in out.warnings)
    parts.append(Text(f"Re-run a state by hand: cd {shell_path(out.workdir)}", style="dim"))
    return Group(*parts)


OPERATIONS: list[AnyOperation] = [
    erase(
        Operation(
            name="bisect",
            summary="Find the first step after which a test fails.",
            input_model=BisectInput,
            output_model=BisectOutput,
            run=_bisect,
            render=render_bisect,
            markdown=lambda out: out.report,
            long_running=True,
        )
    )
]
