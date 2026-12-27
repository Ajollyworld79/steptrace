"""tests: test commands worth trying with `bisect`, so nobody has to remember or type one.

Two sources, best first: the commands the agent itself ran during the session (most often
first), then what the repository declares (package.json scripts, pytest, Makefile, and the
build files in `DECLARED`). Paths into an untracked virtualenv or node_modules are made
absolute, because bisect runs in a fresh clone where they do not exist.
"""

import json
import re
import shlex
import tomllib
from collections import Counter
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field
from rich.console import RenderableType
from rich.table import Table

from steptrace.model import Run, Step
from steptrace.operations import (
    CHOICES,
    POSITIONAL,
    AnyOperation,
    Operation,
    OperationError,
    Progress,
    erase,
)
from steptrace.reconstruct import base_for
from steptrace.redact import contains_secret
from steptrace.run_ops import RUN_HELP
from steptrace.store import ADAPTERS, Settings, load_run, resolve

TEST_RUNNER = re.compile(
    r"\b(?:pytest|py\.test|unittest|tox|nox|manage\.py test"
    r"|vitest|jest|mocha|node --test|deno test|playwright test|cypress run|tsc --noEmit"
    r"|(?:npm|pnpm|yarn|bun)(?: run)? test\S*"
    # Maven and Gradle: a test, check or verify goal, also as `:app:test` or `testDebugUnitTest`.
    r"|(?:mvnw?|gradlew?)(?: \S+)*? (?:[\w:.-]*:)?(?:\w*[tT]est|check|verify)|sbt test"
    r"|dotnet test|go test|cargo test|cargo nextest run|swift test|xcodebuild(?: \S+)*? test"
    r"|rspec|rake (?:test|spec)|rails test|phpunit|pest|composer(?: run)? test|artisan test"
    r"|mix test|flutter test|dart test|zig build test|ctest|bazel test"
    r"|make (?:test|check)|check\.sh)\b"
)
MAX_LOOKUPS = 300
"""Matching tool calls whose full command is read; the newest win."""
LIMIT = 10
LOCAL_TOOLS = re.compile(r"(?<![\w./-])(?:\./)?(\.venv/bin/|venv/bin/|node_modules/\.bin/)")
RUNNERS = {
    "pytest", "py.test", "python", "python3", "uv", "uvx", "poetry", "pipenv", "tox", "nox",
    "npm", "pnpm", "yarn", "bun", "npx", "node", "vitest", "jest", "mocha", "make", "go",
    "cargo", "check.sh", "cd", "env", "timeout", "deno", "playwright", "cypress", "tsc", "mvn",
    "mvnw", "gradle", "gradlew", "sbt", "dotnet", "swift", "xcodebuild", "bundle", "rspec",
    "rake", "rails", "phpunit", "pest", "composer", "php", "mix", "flutter", "dart", "zig",
    "ctest", "bazel",
}  # fmt: skip
"""Programs a test command may consist of; anything else (an editor, curl, a JS wrapper
around a tool call) means it is not a plain test run."""
DECLARED = (
    (("Cargo.toml",), "cargo test"),
    (("go.mod",), "go test ./..."),
    (("mvnw",), "./mvnw test"),
    (("pom.xml",), "mvn test"),
    (("gradlew",), "./gradlew test"),
    (("build.gradle", "build.gradle.kts"), "gradle test"),
    (("*.sln", "*.slnx", "*.csproj", "*.fsproj"), "dotnet test"),
    (("Package.swift",), "swift test"),
    ((".rspec",), "bundle exec rspec"),
    (("phpunit.xml", "phpunit.xml.dist"), "vendor/bin/phpunit"),
    (("mix.exs",), "mix test"),
    (("build.sbt",), "sbt test"),
    (("deno.json", "deno.jsonc"), "deno test"),
)
"""Build files and the test command each implies. A wrapper comes before its tool."""
WRAPPED = {"mvn test": "./mvnw test", "gradle test": "./gradlew test"}
OUTPUT_FILTERS = {"tail", "head", "grep", "rg", "sed", "awk", "tee", "cat", "cut", "sort", "wc"}
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _program(segment: str) -> str | None:
    try:
        words = shlex.split(segment)
    except ValueError:
        return None
    words = [w for w in words if not ASSIGNMENT.match(w)]
    return words[0].rsplit("/", 1)[-1] if words else None


# Expansion, redirection, background and separators other than `&&` and `|`: a
# suggestion is pre-filled as the bisect command, so it must be a plain command line.
UNSAFE_SHELL = re.compile(r"[$`()<>;\n\r]|\|\||(?<!&)&(?!&)|&&&")


def runnable(command: str) -> str | None:
    """The command as bisect should run it, or None if it is not a plain test run.

    Output filters piped after the test are dropped: `pytest | tail` exits with tail's
    status, which would make every state pass.
    """
    # `2>&1` only merges stderr into the output the test result is read from.
    if UNSAFE_SHELL.search(command.replace("2>&1", "")):
        return None
    stages = re.split(r"(?<!\|)\|(?!\|)", command)
    while len(stages) > 1 and _program(stages[-1]) in OUTPUT_FILTERS:
        stages.pop()
    if len(stages) > 1:
        return None
    command = stages[0].strip()
    segments = [s for s in command.split("&&") if s.strip()]
    if not segments or any(_program(s) not in RUNNERS for s in segments):
        return None
    return command if TEST_RUNNER.search(command) else None


class TestsInput(BaseModel):
    run: str = Field(
        default="latest",
        description=RUN_HELP,
        json_schema_extra={POSITIONAL: True, CHOICES: "runs"},
    )


class TestCommand(BaseModel):
    command: str
    source: str
    """Why it is suggested, e.g. "the agent ran it 12 times"."""


class TestsOutput(BaseModel):
    run_id: str
    cwd: str | None
    """Where the commands are meant to run (the repository, if it moved)."""
    commands: list[TestCommand]


def _command_of(value: Any) -> str | None:
    """The shell command in a tool call's input (Claude Code `command`, Codex `cmd`)."""
    if isinstance(value, dict):
        value = value.get("cmd") or value.get("command")
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        if len(value) == 3 and value[0].endswith("sh") and value[1] in ("-c", "-lc"):
            value = value[2]
        else:
            value = shlex.join(value)
    if not isinstance(value, str):
        return None
    command = value.strip()
    return command if command and "\n" not in command else None


def absolutize(command: str, cwd: Path | None) -> str:
    """Points relative venv/node_modules tools at the real repository, if they exist there."""
    if cwd is None:
        return command

    def fix(match: re.Match[str]) -> str:
        target = cwd / match.group(1)
        return f"{shlex.quote(str(target))}/" if target.is_dir() else match.group(0)

    return LOCAL_TOOLS.sub(fix, command)


def _test_runs(run: Run, cwd: Path | None) -> Iterator[tuple[Step, str]]:
    """The session's plain test runs, newest first, with the command as bisect runs it."""
    adapter = ADAPTERS[run.agent]
    candidates = [
        s
        for s in run.steps
        if s.kind == "tool" and s.side_effects == "opaque" and TEST_RUNNER.search(s.summary or "")
    ][-MAX_LOOKUPS:]
    for step in reversed(candidates):
        raw = _command_of(adapter.detail(run, step).input)
        command = runnable(raw) if raw else None
        # Output is redacted, so a command with an inline credential could not be rerun.
        if command is not None and not contains_secret(command):
            yield step, absolutize(command, cwd)


def last_passed(run: Run, command: str, cwd: Path) -> datetime | None:
    """When the session last ran exactly this command and it succeeded."""
    for step, ran in _test_runs(run, cwd):
        if ran == command and step.status == "ok":
            return step.ended_at or step.timestamp
    return None


def _from_session(run: Run, cwd: Path | None) -> list[TestCommand]:
    counts: Counter[str] = Counter()
    last: dict[str, int] = {}
    for step, command in _test_runs(run, cwd):
        counts[command] += 1
        last.setdefault(command, step.index)
    ranked = sorted(counts, key=lambda c: (-counts[c], -last[c]))
    return [
        TestCommand(
            command=c,
            source=f"the agent ran it {counts[c]} time{'s' if counts[c] > 1 else ''}"
            f" (last at #{last[c]})",
        )
        for c in ranked
    ]


def _package_json(cwd: Path) -> list[TestCommand]:
    try:
        scripts = (
            json.loads((cwd / "package.json").read_text(encoding="utf-8")).get("scripts") or {}
        )
    except (OSError, ValueError, AttributeError):
        return []
    runner = next(
        (
            tool
            for lock, tool in (
                ("pnpm-lock.yaml", "pnpm"),
                ("yarn.lock", "yarn"),
                ("bun.lock", "bun"),
                ("bun.lockb", "bun"),
            )
            if (cwd / lock).exists()
        ),
        "npm",
    )
    out: list[TestCommand] = []
    for name, script in scripts.items():
        if not isinstance(script, str) or "no test specified" in script:
            continue
        if name == "test":
            # `bun test` is Bun's own test runner, not the script.
            command = "bun run test" if runner == "bun" else f"{runner} test"
            out.insert(0, TestCommand(command=command, source="package.json"))
        elif name.startswith("test:") or name in ("check", "verify"):
            out.append(TestCommand(command=f"{runner} run {name}", source="package.json"))
    return out


def _python(cwd: Path) -> list[TestCommand]:
    uses_pytest = (cwd / "pytest.ini").exists() or (cwd / "conftest.py").exists()
    try:
        pyproject = tomllib.loads((cwd / "pyproject.toml").read_text(encoding="utf-8"))
        uses_pytest = uses_pytest or "pytest" in pyproject.get("tool", {})
    except (OSError, ValueError):
        pass
    tests = cwd / "tests"
    if not uses_pytest and not (tests.is_dir() and any(tests.glob("test_*.py"))):
        return []
    for venv in (".venv", "venv"):
        python = cwd / venv / "bin" / "python"
        if python.exists():
            command = f"{shlex.quote(str(python))} -m pytest -x -q"
            return [TestCommand(command=command, source=f"pytest in the repository's {venv}")]
    if (cwd / "uv.lock").exists():
        return [TestCommand(command="uv run pytest -x -q", source="pytest (uv project)")]
    return [TestCommand(command="python3 -m pytest -x -q", source="pytest")]


def _from_repository(cwd: Path) -> list[TestCommand]:
    out = _package_json(cwd) + _python(cwd)
    try:
        makefile = (cwd / "Makefile").read_text(encoding="utf-8")
    except OSError:
        makefile = ""
    for target in ("test", "check"):
        if re.search(rf"^{target}:", makefile, re.MULTILINE):
            out.append(TestCommand(command=f"make {target}", source="Makefile"))
    declared: dict[str, str] = {}
    for patterns, command in DECLARED:
        source = next((f.name for p in patterns for f in sorted(cwd.glob(p))), None)
        if source and WRAPPED.get(command) not in declared:
            declared[command] = source
    return out + [TestCommand(command=c, source=s) for c, s in declared.items()]


def _repo_cwd(run: Run, settings: Settings) -> Path | None:
    """The session's directory as it is now: in the repository, also after a move."""
    try:
        located, _, _ = base_for(run, settings.home, None)
    except OperationError:
        return Path(run.cwd) if run.cwd and Path(run.cwd).is_dir() else None
    if located.how == "session cwd" and run.cwd:
        return Path(run.cwd)
    return located.repo.root


def suggest(run: Run, settings: Settings) -> TestsOutput:
    cwd = _repo_cwd(run, settings)
    commands = _from_session(run, cwd)
    if cwd is not None:
        seen = {c.command for c in commands}
        commands += [c for c in _from_repository(cwd) if c.command not in seen]
    return TestsOutput(run_id=run.id, cwd=str(cwd) if cwd else None, commands=commands[:LIMIT])


def _tests(args: TestsInput, progress: Progress) -> TestsOutput:
    settings = Settings.from_env()
    return suggest(load_run(settings, resolve(settings, args.run)), settings)


def _render(out: TestsOutput) -> RenderableType:
    if not out.commands:
        return "No test commands found. Pass your own: steptrace bisect <id> --test '<command>'"
    table = Table(box=None, header_style="bold", pad_edge=False)
    table.add_column("command")
    table.add_column("why", style="dim")
    for c in out.commands:
        table.add_row(c.command, c.source)
    return table


OPERATIONS: list[AnyOperation] = [
    erase(
        Operation(
            name="tests",
            summary="Suggest test commands for bisect: the agent's own, then the repository's.",
            input_model=TestsInput,
            output_model=TestsOutput,
            run=_tests,
            render=_render,
        )
    )
]
