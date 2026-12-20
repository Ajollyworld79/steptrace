"""Checks that the newest Claude Code and Codex sessions on this machine still parse cleanly.

Run it daily (cron or launchd) to notice a log-format change the day an agent updates:

    uv run scripts/canary.py

Exits 1 when the newest session of an agent has unknown entry types or fields, unparsable
lines, or comes from a version outside the tested range in its adapter spec. Fix drift by
editing the spec in src/steptrace/adapters/specs/. Prints no titles, paths or content.
"""

import sys

from steptrace.model import Agent, RunSummary
from steptrace.operations import no_progress
from steptrace.state_ops import DoctorInput, _doctor
from steptrace.store import DEMO_SESSION, Settings, list_runs


def main() -> int:
    newest: dict[Agent, RunSummary] = {}
    for run in list_runs(Settings.from_env()):  # newest first
        if run.session_id != DEMO_SESSION:
            newest.setdefault(run.agent, run)
    if not newest:
        print("No sessions on this machine; nothing to check.")
        return 0
    failed = False
    for agent, run in sorted(newest.items()):
        out = _doctor(DoctorInput(run=run.id), no_progress)
        row = out.rows[0]
        problems = [
            f"{n} {what}"
            for n, what in (
                (row.unknown_entry_types, "unknown entry types"),
                (row.unknown_fields, "unknown fields"),
                (row.unparsable_lines, "unparsable lines"),
            )
            if n
        ]
        if not row.version_tested:
            problems.append("version outside the tested range")
        print(f"{agent} {row.version or '?'} ({row.id}): {'; '.join(problems) or 'ok'}")
        for entry in out.drift:
            if entry.entry_types:
                print(f"  new entry types: {', '.join(entry.entry_types)}")
            for kind, fields in entry.fields.items():
                print(f"  new fields on {kind}: {', '.join(fields)}")
        failed = failed or bool(problems)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
