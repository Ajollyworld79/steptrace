"""checkout, verify and doctor: rebuild a session's files and judge how trustworthy that is."""

import json
from collections import Counter
from pathlib import Path

from pydantic import BaseModel, Field
from rich.console import Group, RenderableType
from rich.table import Table
from rich.text import Text

from steptrace.blobs import BlobStore
from steptrace.gitrepo import remove_tree
from steptrace.model import Agent
from steptrace.operations import (
    CHOICES,
    POSITIONAL,
    AnyOperation,
    Operation,
    OperationError,
    Progress,
    erase,
)
from steptrace.reconstruct import (
    Check,
    FileVersion,
    Reconstruction,
    StepFidelity,
    load_reconstruction,
)
from steptrace.redact import shown_path
from steptrace.run_ops import RUN_HELP
from steptrace.store import Settings, inside, list_runs, load_run, resolve, safe_name

REPO_HELP = "Path to the session's repository, if it has moved since the session ran."
MARKER = "steptrace-checkout.json"
STATUS_STYLE = {"ok": "green", "opaque": "yellow", "uncertain": "yellow", "mismatch": "bold red"}


# ---------------------------------------------------------------- checkout


class CheckoutInput(BaseModel):
    run: str = Field(description=RUN_HELP, json_schema_extra={POSITIONAL: True, CHOICES: "runs"})
    at: int = Field(
        ge=0,
        description="Step number; files are restored as they were right after this step.",
        json_schema_extra={POSITIONAL: True},
    )
    dir: str | None = Field(
        default=None,
        description="Where to create the checkout (default: ~/.steptrace/checkouts/<id>-<step>).",
    )
    repo: str | None = Field(default=None, description=REPO_HELP)


class CheckoutOutput(BaseModel):
    dir: str
    repo: str
    base_commit: str
    at: int
    written: list[str]
    deleted: list[str]
    unknown: list[str]
    """Files whose content at this step could not be determined, or whose location resolves
    outside the checkout (a symlinked folder); left as in the base."""
    outside_repo: list[str]
    attention: list[StepFidelity]
    """Steps up to `at` with a failed check or unknown content."""
    opaque_steps: int
    """Steps up to `at` that may have changed files without the log recording how."""


def _prepare_dir(dest: Path) -> None:
    if dest.exists():
        if (dest / ".git" / MARKER).is_file():
            remove_tree(dest)  # an earlier steptrace checkout; safe to replace
        elif any(dest.iterdir()):
            raise OperationError(f"{dest} exists and is not empty; choose another --dir.")
        else:
            dest.rmdir()
    dest.parent.mkdir(parents=True, exist_ok=True)


def latest_versions(recon: Reconstruction, at: int) -> dict[str, FileVersion]:
    latest: dict[str, FileVersion] = {}
    for version in recon.versions:
        if version.step <= at:
            latest[version.path] = version
    return latest


def _checkout(args: CheckoutInput, progress: Progress) -> CheckoutOutput:
    settings = Settings.from_env()
    run = load_run(settings, resolve(settings, args.run))
    if args.at >= len(run.steps):
        raise OperationError(f"{run.id} has {len(run.steps)} steps (0-{len(run.steps) - 1}).")
    progress("Rebuilding files from the log")
    recon = load_reconstruction(run, settings, args.repo)
    short = safe_name(run.short_id or run.session_id[:12])
    dest = (
        Path(args.dir).expanduser()
        if args.dir
        else settings.home / "checkouts" / f"{short}-{args.at}"
    )
    dest = dest.resolve()
    _prepare_dir(dest)
    progress(f"Cloning {recon.repo} at {recon.base_commit[:10]}")
    from steptrace.gitrepo import Repo

    Repo(Path(recon.repo)).clone_at(dest, recon.base_commit)
    blobs = BlobStore(settings.home / "blobs")
    written: list[str] = []
    deleted: list[str] = []
    unknown: list[str] = []
    for path, version in sorted(latest_versions(recon, args.at).items()):
        target = dest / path
        if not inside(dest, target):
            # Only a symlinked folder in the clone gets here; never write through it.
            unknown.append(path)
        elif not version.known:
            unknown.append(path)
        elif version.blob is None:
            if target.exists():
                target.unlink()
                deleted.append(path)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            # Exact bytes: text mode would add CRLF on Windows and change every line.
            target.write_bytes(blobs.get(version.blob).encode())
            written.append(path)
    (dest / ".git" / MARKER).write_text(
        json.dumps({"run": run.id, "at": args.at}), encoding="utf-8"
    )
    upto = [s for s in recon.steps if s.index <= args.at]
    attention = [s for s in upto if s.status in ("mismatch", "uncertain")]
    opaque = sum(s.status == "opaque" for s in upto)
    return CheckoutOutput(
        dir=str(dest),
        repo=recon.repo,
        base_commit=recon.base_commit,
        at=args.at,
        written=written,
        deleted=deleted,
        unknown=unknown,
        outside_repo=recon.outside_repo,
        attention=attention,
        opaque_steps=opaque,
    )


def _render_checkout(out: CheckoutOutput) -> RenderableType:
    counts = Counter(s.status for s in out.attention)
    parts: list[RenderableType] = [
        Text.assemble(("Checkout ready: ", "bold"), (shown_path(out.dir), "bold cyan")),
        Text(
            f"{shown_path(out.repo)} at {out.base_commit[:10]}"
            f" + the agent's changes through step {out.at}: "
            f"{len(out.written)} written, {len(out.deleted)} deleted, {len(out.unknown)} unknown."
            " `git diff` in the checkout shows what the agent changed."
        ),
    ]
    if out.unknown:
        parts.append(Text(f"Unknown (left as in base): {', '.join(out.unknown)}", style="yellow"))
    if counts:
        summary = ", ".join(f"{n} {status}" for status, n in sorted(counts.items()))
        note = f"Steps needing attention up to here: {summary} (see `steptrace verify`)."
        parts.append(Text(note))
    if out.opaque_steps:
        parts.append(
            Text(
                f"{out.opaque_steps} opaque step(s) up to here could have changed files.",
                style="dim",
            )
        )
    return Group(*parts)


# ---------------------------------------------------------------- verify


class VerifyInput(BaseModel):
    run: str = Field(
        default="latest",
        description=RUN_HELP,
        json_schema_extra={POSITIONAL: True, CHOICES: "runs"},
    )
    repo: str | None = Field(default=None, description=REPO_HELP)


class VerifySummary(BaseModel):
    checks: int
    failed_checks: int
    files: int
    unknown_files: int
    steps: dict[str, int]


class VerifyOutput(BaseModel):
    run_id: str
    repo: str
    located_by: str
    base_commit: str
    base_note: str
    summary: VerifySummary
    checks: list[Check]
    steps: list[StepFidelity]
    outside_repo: list[str]


def _summary(recon: Reconstruction) -> VerifySummary:
    final = latest_versions(recon, max((v.step for v in recon.versions), default=0))
    return VerifySummary(
        checks=len(recon.checks),
        failed_checks=sum(not c.ok for c in recon.checks),
        files=len(final),
        unknown_files=sum(not v.known for v in final.values()),
        steps=dict(Counter(s.status for s in recon.steps)),
    )


def _verify(args: VerifyInput, progress: Progress) -> VerifyOutput:
    settings = Settings.from_env()
    run = load_run(settings, resolve(settings, args.run))
    progress("Rebuilding files from the log")
    recon = load_reconstruction(run, settings, args.repo)
    return VerifyOutput(
        run_id=recon.run_id,
        repo=recon.repo,
        located_by=recon.located_by,
        base_commit=recon.base_commit,
        base_note=recon.base_note,
        summary=_summary(recon),
        checks=recon.checks,
        steps=recon.steps,
        outside_repo=recon.outside_repo,
    )


def _render_verify(out: VerifyOutput) -> RenderableType:
    s = out.summary
    verdict = (
        Text("All checks passed.", style="bold green")
        if s.failed_checks == 0 and not s.unknown_files
        else Text(
            f"{s.failed_checks} of {s.checks} checks failed; {s.unknown_files} file(s) unknown.",
            style="bold red" if s.failed_checks else "bold yellow",
        )
    )
    parts: list[RenderableType] = [
        Text.assemble(("Repository: ", "bold"), f"{shown_path(out.repo)} ({out.located_by})"),
        Text.assemble(("Base: ", "bold"), out.base_note),
        Text(
            f"{s.checks} checks, {s.files} files rebuilt. Steps: "
            + ", ".join(f"{n} {k}" for k, n in sorted(s.steps.items()))
        ),
        verdict,
    ]
    table = Table(box=None, header_style="bold", pad_edge=False)
    for col in ("step", "status", "why"):
        table.add_column(col, overflow="fold")
    for step in out.steps:
        if step.status in ("mismatch", "uncertain"):
            table.add_row(
                str(step.index),
                Text(step.status, style=STATUS_STYLE[step.status]),
                "; ".join(step.reasons),
            )
    if table.row_count:
        parts.append(table)
    if out.outside_repo:
        parts.append(Text(f"Outside the repository (ignored): {', '.join(out.outside_repo)}"))
    return Group(*parts)


# ---------------------------------------------------------------- doctor


class DoctorInput(BaseModel):
    run: str | None = Field(
        default=None,
        description="Only this session (default: all sessions).",
        json_schema_extra={POSITIONAL: True, CHOICES: "runs"},
    )
    verify: bool = Field(
        default=False, description="Also rebuild each session's files (slower; needs the repos)."
    )


class DoctorRow(BaseModel):
    """Contains no titles, paths or content, so it can be shared in a bug report."""

    id: str
    agent: Agent
    version: str | None
    version_tested: bool
    steps: int
    file_changes: int
    unknown_entry_types: int
    unknown_fields: int
    unparsable_lines: int
    warnings: int
    rebuild: str | None = None
    """ok, mismatch, uncertain, no git, repo not found or error; None without --verify."""
    failed_checks: int | None = None
    unknown_files: int | None = None


class DriftEntry(BaseModel):
    agent: Agent
    version: str | None
    entry_types: list[str]
    fields: dict[str, list[str]]


class DoctorOutput(BaseModel):
    rows: list[DoctorRow]
    drift: list[DriftEntry]


def _rebuild_status(error: OperationError) -> str:
    message = str(error)
    if "outside a git repository" in message:
        return "no git"
    if "Could not find the git repository" in message:
        return "repo not found"
    return "error"


def _doctor(args: DoctorInput, progress: Progress) -> DoctorOutput:
    settings = Settings.from_env()
    summaries = [resolve(settings, args.run)] if args.run else list_runs(settings)
    rows: list[DoctorRow] = []
    drift: dict[tuple[str, str | None], DriftEntry] = {}
    for n, summary in enumerate(summaries):
        progress(f"Checking {summary.short_id or summary.session_id}", n / max(len(summaries), 1))
        run = load_run(settings, summary)
        d = run.diagnostics
        row = DoctorRow(
            id=run.short_id or summary.short_id or run.session_id,
            agent=run.agent,
            version=run.version,
            version_tested=d.version_tested,
            steps=run.counts.steps,
            file_changes=run.counts.file_changes,
            unknown_entry_types=len(d.unknown_entry_types),
            unknown_fields=sum(len(v) for v in d.unknown_fields.values()),
            unparsable_lines=d.unparsable_lines,
            warnings=len(d.warnings),
        )
        if d.unknown_entry_types or d.unknown_fields:
            entry = drift.setdefault(
                (run.agent, run.version),
                DriftEntry(agent=run.agent, version=run.version, entry_types=[], fields={}),
            )
            entry.entry_types = sorted({*entry.entry_types, *d.unknown_entry_types})
            for kind, fields in d.unknown_fields.items():
                entry.fields[kind] = sorted({*entry.fields.get(kind, []), *fields})
        if args.verify and run.counts.file_changes:
            try:
                recon = load_reconstruction(run, settings)
            except OperationError as exc:
                row.rebuild = _rebuild_status(exc)
            else:
                s = _summary(recon)
                row.failed_checks = s.failed_checks
                row.unknown_files = s.unknown_files
                row.rebuild = (
                    "mismatch" if s.failed_checks else "uncertain" if s.unknown_files else "ok"
                )
        rows.append(row)
    return DoctorOutput(rows=rows, drift=list(drift.values()))


def _render_doctor(out: DoctorOutput) -> RenderableType:
    table = Table(box=None, header_style="bold")
    cols = ("id", "agent", "version", "steps", "edits", "drift", "warnings", "rebuild")
    for col in cols:
        table.add_column(col, no_wrap=True)
    for r in out.rows:
        drift = r.unknown_entry_types + r.unknown_fields + r.unparsable_lines
        rebuild = r.rebuild or "-"
        if r.failed_checks:
            rebuild += f" ({r.failed_checks} failed)"
        table.add_row(
            r.id,
            r.agent,
            Text(r.version or "?", style="" if r.version_tested else "yellow"),
            str(r.steps),
            str(r.file_changes),
            Text(str(drift), style="yellow" if drift else ""),
            str(r.warnings),
            Text(rebuild, style=STATUS_STYLE.get(r.rebuild or "", "")),
        )
    parts: list[RenderableType] = [table]
    for entry in out.drift:
        fields = "; ".join(f"{k}: {', '.join(v)}" for k, v in entry.fields.items())
        parts.append(
            Text(
                f"Drift in {entry.agent} {entry.version}: types {entry.entry_types or '-'}"
                f"{'; fields ' + fields if fields else ''}",
                style="yellow",
            )
        )
    note = "Shareable: `steptrace doctor --json` has no titles, paths or content."
    parts.append(Text(note, style="dim"))
    return Group(*parts)


OPERATIONS: list[AnyOperation] = [
    erase(
        Operation(
            name="checkout",
            summary="Recreate the repository as it was right after a step, in a separate clone.",
            input_model=CheckoutInput,
            output_model=CheckoutOutput,
            run=_checkout,
            render=_render_checkout,
            long_running=True,
        )
    ),
    erase(
        Operation(
            name="verify",
            summary="Rebuild a session's files and check them against what the log can prove.",
            input_model=VerifyInput,
            output_model=VerifyOutput,
            run=_verify,
            render=_render_verify,
            long_running=True,
        )
    ),
    erase(
        Operation(
            name="doctor",
            summary="How well steptrace understands each session; shareable without content.",
            input_model=DoctorInput,
            output_model=DoctorOutput,
            run=_doctor,
            render=_render_doctor,
            long_running=True,
        )
    ),
]
