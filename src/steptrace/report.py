"""A bisect result as Markdown: for a GitHub issue, or for the agent that has to fix it."""

import os
import re
import shlex
from pathlib import Path
from typing import TYPE_CHECKING

from steptrace.redact import shown_path

if TYPE_CHECKING:
    from steptrace.bisect import BisectOutput
    from steptrace.why import WhyOutput

MAX_DIFF = 6000
MAX_QUOTE = 1000
MAX_OUTPUT_LINES = 40
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def _fenced(text: str, language: str = "") -> str:
    """A code block whose fence is longer than any run of backticks inside it."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{language}\n{text.rstrip()}\n{fence}"


def _code(text: str) -> str:
    """Inline code; a command may itself contain backticks."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    ticks = "`" * (longest + 1)
    pad = " " if longest else ""
    return f"{ticks}{pad}{text}{pad}{ticks}"


def _shortened(text: str, limit: int, rest: str = "shortened") -> str:
    """`rest` says what was left out, or where to read it."""
    return text if len(text) <= limit else f"{text[:limit].rstrip()}\n[… {rest}]"


def _quote(text: str) -> str:
    return "\n".join(
        f"> {line}".rstrip() for line in _shortened(text.strip(), MAX_QUOTE).split("\n")
    )


def _file(path: str, roots: list[str | None]) -> str:
    for root in roots:
        if root and Path(path).is_relative_to(root):
            return Path(path).relative_to(root).as_posix()
    return shown_path(path)


def commit_report(out: "WhyOutput", headline: str, failing: list[str], output: str) -> str:
    """`output` is what the test prints on the code as it is now."""
    test = _code(out.test)
    parts = [f"# {headline}"]
    if out.result != "found":
        parts.append(f"Test: {test}")
        if out.candidates:
            parts.append("\n".join(f"- {c.hash[:8]} {c.subject}" for c in out.candidates))
        if output.strip() and out.result != "passes_now":
            parts += ["## How it fails now", _tail(output, out.workdir)]
        parts += _doubts(out.warnings)
        return _cleaned(parts)
    if out.last_good:
        good = out.last_good
        parts.append(
            f"{test} last passes at commit {good.hash[:8]} ({good.at:%Y-%m-%d}): {good.subject}"
        )
    if output.strip() and out.session is None:  # else the session's report shows it
        parts.append("## How it fails now")
        if failing:
            parts.append("\n".join(f"- {_code(name)}" for name in failing))
        parts.append(_tail(output, out.workdir))
    if out.session is not None:
        # The session's own report without its heading, which is in the headline here.
        _, _, step = out.session.report.partition("\n\n")
        parts += [
            f"## The step\n\nSession: {out.session_title or out.session.run_id}",
            step.strip(),
        ]
        parts += _doubts(out.warnings)
        return _cleaned(parts)
    parts.append("## The change")
    more = [f"- … {len(out.files) - 30} more"] if len(out.files) > 30 else []
    parts.append("\n".join([*(f"- {_code(f)}" for f in out.files[:30]), *more]))
    if out.diff:
        full = f"git show {out.culprit.hash[:8]}" if out.culprit else "git diff HEAD"
        parts.append(_fenced(_shortened(out.diff, MAX_DIFF, f"the rest: {full}"), "diff"))
    parts += _doubts(out.warnings)
    parts += [
        "## What now",
        "The code may have changed since, so find the cause in the current files rather than"
        " reverting the diff. Keep what the change set out to do, fix what it broke, and run"
        f" {test} until it passes.",
    ]
    return _cleaned(parts)


def _doubts(warnings: list[str]) -> list[str]:
    return ["## Reasons for doubt", "\n".join(f"- {w}" for w in warnings)] if warnings else []


def _cleaned(parts: list[str]) -> str:
    # Quoted text and test output may name files in the user's home folder.
    return _ANSI.sub("", "\n\n".join(parts) + "\n").replace(f"{Path.home()}/", "~/")


def _tail(output: str, workdir: str) -> str:
    output = _ANSI.sub("", output).strip()
    # The test ran in steptrace's clone; whoever fixes this must edit the real repository.
    # Resolved first: on macOS it is /private/tmp/…, which contains /tmp/….
    for clone in (str(Path(workdir).resolve()), workdir):
        output = output.replace(f"{clone}{os.sep}", "")
    lines = output.splitlines()
    if len(lines) > MAX_OUTPUT_LINES:
        lines = ["[… shortened]", *lines[-MAX_OUTPUT_LINES:]]
    return _fenced("\n".join(lines), "text")


def markdown_report(
    out: "BisectOutput", *, agent: str, cwd: str | None, failing: list[str], headline: str
) -> str:
    """`headline` is what the terminal says; it is the whole story when nothing was found."""
    test = _code(out.test)
    parts: list[str] = []
    if out.first_bad_step is None:
        parts += ["# Bisect found no single bad step", headline, f"Test: {test}"]
    else:
        bad = out.first_bad_step
        good = (
            "at the base commit" if out.last_good_step is None else f"after #{out.last_good_step}"
        )
        parts += [
            f"# Step #{bad} broke the test",
            f"{test} passes {good} and fails after step #{bad} of a {agent} session.",
        ]
        parts += _failure(out, failing)
        parts += _change(out, cwd)
    if out.context:
        parts.append("## What led to it")
        parts += [f"**#{n.index} {n.kind}**\n\n{_quote(n.text)}" for n in out.context]
    parts += _doubts(out.warnings)
    if out.first_bad_step is not None:
        parts += _next(out, test)
    return _cleaned(parts)


def _failure(out: "BisectOutput", failing: list[str]) -> list[str]:
    probe = next((p for p in out.probes if p.step == out.first_bad_step), None)
    if probe is None or not _ANSI.sub("", probe.output).strip():
        return []
    parts = ["## How it fails"]
    if failing:
        parts.append("\n".join(f"- {_code(name)}" for name in failing))
    return [*parts, _tail(probe.output, out.workdir)]


def _change(out: "BisectOutput", cwd: str | None) -> list[str]:
    if out.culprit is None or not out.culprit.diffs:
        return []
    parts = [f"## The change in step #{out.first_bad_step}"]
    for diff in out.culprit.diffs:
        parts.append(f"{diff.op} {_code(_file(diff.path, [cwd, out.repo]))}")
        if diff.diff:
            rest = f"the rest: steptrace step {out.run_id} {out.first_bad_step}"
            parts.append(_fenced(_shortened(diff.diff, MAX_DIFF, rest), "diff"))
    return parts


def _next(out: "BisectOutput", test: str) -> list[str]:
    last = max(out.probes, key=lambda p: p.state)
    if last.verdict == "pass":
        return ["## What now", "The test passes again at the end of the session."]
    setup = f" --setup {shlex.quote(out.setup)}" if out.setup else ""
    again = f"steptrace bisect {out.run_id} --test {shlex.quote(out.test)}{setup}"
    return [
        "## What now",
        "The test still fails at the end of the session. The code may have changed since this"
        " step, so find the cause in the current files rather than reverting the diff. Keep what"
        f" the change set out to do, fix what it broke, and run {test} until it passes.",
        f"To repeat this bisect:\n\n{_fenced(again, 'sh')}",
    ]
