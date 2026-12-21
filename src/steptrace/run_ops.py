"""ls, show and step: browse agent sessions and their timelines."""

from pathlib import Path

from pydantic import BaseModel, Field
from rich.console import Group, RenderableType
from rich.markup import escape
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from steptrace.adapters.base import StepDetail
from steptrace.model import Agent, Run, RunSummary, Step
from steptrace.operations import (
    CHOICES,
    POSITIONAL,
    AnyOperation,
    Operation,
    OperationError,
    Progress,
    erase,
)
from steptrace.redact import shown_path
from steptrace.store import ADAPTERS, Settings, list_runs, load_run, resolve

RUN_HELP = (
    "Session: `latest`, `demo`, a full id (codex:<uuid>) or a unique prefix of the session id."
)


# ---------------------------------------------------------------- ls


class LsInput(BaseModel):
    agent: Agent | None = Field(default=None, description="Only this agent.")
    project: str | None = Field(default=None, description="Only sessions whose cwd contains this.")
    limit: int = Field(default=20, ge=1, le=1000, description="Maximum number of sessions.")


class LsOutput(BaseModel):
    runs: list[RunSummary]
    total: int


def _ls(args: LsInput, progress: Progress) -> LsOutput:
    runs = list_runs(Settings.from_env(), args.agent)
    if args.project:
        runs = [r for r in runs if r.cwd and args.project in r.cwd]
    return LsOutput(runs=runs[: args.limit], total=len(runs))


def _when(run: RunSummary) -> str:
    moment = run.ended_at or run.started_at
    return moment.astimezone().strftime("%Y-%m-%d %H:%M") if moment else "-"


def _size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024  # type: ignore[assignment]
    raise AssertionError


def _render_ls(out: LsOutput) -> RenderableType:
    rows = [
        (
            r.short_id or r.session_id,
            r.agent,
            _when(r),
            _size(r.size_bytes),
            Path(r.cwd).name if r.cwd else "-",
            escape(f"[{r.thread_source}] " if r.thread_source else "") + escape(r.title or ""),
        )
        for r in out.runs
    ]
    # The id is what users copy into `show`, so it and the short metadata never shrink;
    # only project and title give way on narrow terminals. Without `expand`, Rich ignores
    # the title's ratio and shrinks every column alike, down to nothing.
    table = Table(box=None, header_style="bold", expand=True)
    for i, col in enumerate(("id", "agent", "last activity", "size", "project", "title")):
        fixed = i < 4
        table.add_column(
            col,
            no_wrap=True,
            overflow="ellipsis",
            min_width=max((len(row[i]) for row in rows), default=len(col)) if fixed else None,
            max_width=24 if col == "project" else None,
            ratio=1 if col == "title" else None,
        )
    for row in rows:
        table.add_row(*row)
    shown = f"{len(out.runs)} of {out.total} sessions" if out.total > len(out.runs) else ""
    return Group(table, Text(shown, style="dim")) if shown else table


# ---------------------------------------------------------------- show


class ShowInput(BaseModel):
    run: str = Field(
        default="latest",
        description=RUN_HELP,
        json_schema_extra={POSITIONAL: True, CHOICES: "runs"},
    )
    filter: str | None = Field(
        default=None, description="Only steps whose tool, summary or file paths contain this."
    )
    edits_only: bool = Field(default=False, description="Only steps that change files.")


def _matches(step: Step, needle: str) -> bool:
    needle = needle.lower()
    haystack = [step.tool or "", step.summary, *(e.path for e in step.effects)]
    return any(needle in h.lower() for h in haystack)


def _show(args: ShowInput, progress: Progress) -> Run:
    settings = Settings.from_env()
    summary = resolve(settings, args.run)
    progress(f"Reading {summary.id} ({_size(summary.size_bytes)})")
    run = load_run(settings, summary)
    steps = run.steps
    if args.edits_only:
        steps = [s for s in steps if s.effects or s.side_effects == "opaque"]
    if args.filter:
        steps = [s for s in steps if _matches(s, args.filter)]
    return run.model_copy(update={"steps": steps})


KIND_STYLE = {
    "user": "bold cyan",
    "assistant": "green",
    "reasoning": "dim",
    "tool": "yellow",
    "file_change": "magenta",
    "event": "blue",
}


def _effects_text(step: Step) -> Text:
    text = Text()
    for e in step.effects:
        name = Path(e.path).name
        text.append(f"{e.op} {name} ", style="magenta")
        text.append(f"+{e.added}", style="green")
        text.append(f"/-{e.removed} ", style="red")
    if step.side_effects == "opaque":
        text.append("opaque", style="bold yellow")
    elif step.side_effects == "unknown":
        text.append("unknown", style="dim yellow")
    return text


def _render_show(run: Run) -> RenderableType:
    c = run.counts
    header = Text.assemble(
        (run.title or run.id, "bold"),
        f"\n{run.id} · {run.agent} {run.version or ''} · {shown_path(run.cwd)}",
        f" · {run.git_branch or ''} {(run.git_commit or '')[:10]}".rstrip(" ·"),
        f"\n{c.steps} steps · {c.tool_calls} tool calls · {c.file_changes} file changes in "
        f"{c.files_touched} files · {c.opaque_steps} opaque · {c.errors} errors",
    )
    table = Table(box=None, header_style="bold", pad_edge=False)
    for col in ("#", "time", "kind", "tool", "summary", "effects"):
        table.add_column(col, overflow="ellipsis", no_wrap=col != "summary")
    for s in run.steps:
        table.add_row(
            str(s.index),
            s.timestamp.astimezone().strftime("%H:%M:%S") if s.timestamp else "",
            Text(s.kind + (" (sub)" if s.sidechain else ""), style=KIND_STYLE.get(s.kind, "")),
            s.tool or "",
            Text(s.summary, style="red" if s.status == "error" else ""),
            _effects_text(s),
        )
    parts: list[RenderableType] = [header, table]
    d = run.diagnostics
    notes = list(d.warnings)
    if d.unknown_entry_types:
        notes.append(f"Unknown entry types skipped: {d.unknown_entry_types}")
    if d.unknown_fields:
        notes.append(f"New fields seen: {d.unknown_fields}")
    if d.unparsable_lines:
        notes.append(f"{d.unparsable_lines} unparsable line(s) skipped")
    parts.extend(Text(f"⚠ {n}", style="yellow") for n in notes)
    return Group(*parts)


# ---------------------------------------------------------------- step


class StepInput(BaseModel):
    run: str = Field(description=RUN_HELP, json_schema_extra={POSITIONAL: True, CHOICES: "runs"})
    index: int = Field(
        ge=0, description="Step number from `steptrace show`.", json_schema_extra={POSITIONAL: True}
    )


def _step(args: StepInput, progress: Progress) -> StepDetail:
    settings = Settings.from_env()
    summary = resolve(settings, args.run)
    run = load_run(settings, summary)
    if args.index >= len(run.steps):
        raise OperationError(f"{run.id} has {len(run.steps)} steps (0-{len(run.steps) - 1}).")
    return ADAPTERS[run.agent].detail(run, run.steps[args.index])


def _render_step(d: StepDetail) -> RenderableType:
    s = d.step
    parts: list[RenderableType] = [
        Text.assemble(
            (f"#{s.index} {s.kind}", "bold"),
            f" {s.tool or ''}",
            f"  {s.timestamp.isoformat() if s.timestamp else ''}",
            (f"  {s.status}", "red" if s.status == "error" else "green") if s.status else "",
        )
    ]
    if d.input is not None:
        parts.append(Text("input", style="bold underline"))
        if isinstance(d.input, str):
            parts.append(Text(d.input))
        else:
            parts.append(Syntax(_json(d.input), "json", word_wrap=True))
    if d.result:
        parts.append(Text("result", style="bold underline"))
        parts.append(Text(d.result))
    for diff in d.diffs:
        parts.append(Text(f"{diff.op} {shown_path(diff.path)}", style="bold magenta"))
        if diff.diff:
            parts.append(Syntax(diff.diff, "diff", word_wrap=True))
    return Group(*parts)


def _json(value: object) -> str:
    import json

    return json.dumps(value, indent=2, ensure_ascii=False)


OPERATIONS: list[AnyOperation] = [
    erase(
        Operation(
            name="ls",
            summary="List your coding agents' sessions, newest first.",
            input_model=LsInput,
            output_model=LsOutput,
            run=_ls,
            render=_render_ls,
        )
    ),
    erase(
        Operation(
            name="show",
            summary="Show a session's timeline: messages, tool calls and file changes.",
            input_model=ShowInput,
            output_model=Run,
            run=_show,
            render=_render_show,
        )
    ),
    erase(
        Operation(
            name="step",
            summary="Show one step in full: input, result and diffs.",
            input_model=StepInput,
            output_model=StepDetail,
            run=_step,
            render=_render_step,
        )
    ),
]
