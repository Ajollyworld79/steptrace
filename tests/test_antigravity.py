"""Google Antigravity adapter, on transcripts in the form agy 1.1.10 writes them."""

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from steptrace.adapters.antigravity import AntigravityAdapter
from steptrace.bisect import BisectInput, _bisect
from steptrace.model import Run
from steptrace.operations import no_progress
from steptrace.reconstruct import load_reconstruction
from steptrace.store import Settings, load_run, resolve
from tests.gitutil import make_repo

SESSION = "44d3f516-8a34-4104-ab0c-040cc9010c83"


class Transcript:
    def __init__(self, brain: Path, repo: Path) -> None:
        self.path = brain / SESSION / ".system_generated" / "logs" / "transcript_full.jsonl"
        self.repo = repo
        self.lines: list[dict[str, Any]] = []

    def add(self, kind: str, source: str = "MODEL", status: str = "DONE", **extra: Any) -> None:
        n = len(self.lines)
        self.lines.append(
            {
                "step_index": n,
                "source": source,
                "type": kind,
                "status": status,
                "created_at": f"2026-12-21T23:{n // 60:02}:{n % 60:02}Z",
                **extra,
            }
        )

    def user(self, text: str) -> None:
        added = "<ADDITIONAL_METADATA>\nx\n</ADDITIONAL_METADATA>"
        wrapped = f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n{added}"
        self.add("USER_INPUT", "USER_EXPLICIT", content=wrapped)

    def turn(self, *calls: tuple[str, dict[str, Any]], **extra: Any) -> None:
        self.add("PLANNER_RESPONSE", tool_calls=[{"name": n, "args": a} for n, a in calls], **extra)

    def result(self, text: str = "ok", status: str = "DONE", **extra: Any) -> None:
        times = "Created At: 2026-12-22T00:47:23+01:00\nCompleted At: 2026-12-22T00:47:23+01:00\n"
        self.add("GENERIC", status=status, content=times + text, **extra)

    def edit(self, name: str, old: str, new: str) -> None:
        args = {"Path": str(self.repo / name), "Target": old, "Replacement": new}
        self.turn(("edit_file", args))
        self.result("Made 1 replacement")

    def save(self) -> Path:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("".join(json.dumps(e) + "\n" for e in self.lines), encoding="utf-8")
        return self.path


def write_index(data: Path, workspace: Path, title: str = "") -> None:
    db = sqlite3.connect(data / "conversation_summaries.db")
    db.execute("PRAGMA journal_mode=WAL")  # as Antigravity leaves it
    db.execute(
        "CREATE TABLE conversation_summaries (conversation_id text, title text,"
        " workspace_uris text, parent_conversation_id text)"
    )
    db.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, '')",
        (SESSION, title, json.dumps([workspace.as_uri()])),
    )
    db.commit()
    db.close()


@pytest.fixture
def log(env: Path) -> Transcript:
    repo = env / "shop"
    make_repo(repo, {"a.py": 'A = 1\nB = 1\nNAME = "x"\n', "notes.txt": "one\ntwo\n"})
    transcript = Transcript(env / "antigravity" / "brain", repo)
    transcript.path.parent.mkdir(parents=True)
    write_index(env / "antigravity", repo)
    return transcript


def load() -> Run:
    settings = Settings.from_env()
    return load_run(settings, resolve(settings, SESSION))


def test_reads_a_session(log: Transcript) -> None:
    log.user("Tidy up the shop")
    log.turn(("run_command", {"CommandLine": "pytest -q"}), thinking="Run them first")
    log.result("Command exited with code 1.\n\n1 failed", exit_code=1)
    log.add("PLANNER_RESPONSE", content="One test fails.")
    log.save()
    run = load()
    assert (run.agent, run.title, run.cwd) == ("antigravity", "Tidy up the shop", str(log.repo))
    assert [(s.kind, s.summary) for s in run.steps] == [
        ("user", "Tidy up the shop"),
        ("reasoning", "Run them first"),
        ("tool", "pytest -q"),
        ("assistant", "One test fails."),
    ]
    command = run.steps[2]
    assert (command.status, command.side_effects) == ("error", "opaque")
    detail = AntigravityAdapter().detail(run, command)
    assert detail.result == "Command exited with code 1.\n\n1 failed"  # without the times
    assert run.diagnostics.unknown_entry_types == {}
    assert run.diagnostics.unknown_fields == {}


def test_rebuilds_every_kind_of_edit(log: Transcript) -> None:
    repo = log.repo
    log.user("Edit")
    log.turn(("write_file", {"Path": str(repo / "src/b.py"), "Content": "one\n"}))
    log.result("Created file.")
    several = [
        {"Target": "A = 1", "Replacement": "A = 10"},
        {"Target": "B = 1", "Replacement": "B = 20"},
    ]
    log.turn(("edit_file", {"Path": str(repo / "a.py"), "Edits": several}))
    log.result("Applied 2 edits")
    log.turn(("edit_file", {"Path": str(repo / "notes.txt"), "Target": "nine", "Replacement": "x"}))
    log.result("Encountered error", status="ERROR", error="target content not found in the file")
    log.turn(
        ("write_file", {"Path": str(repo / "notes.txt"), "Content": "new\n", "Overwrite": True})
    )
    log.result("Created file.")
    log.save()
    run = load()
    recon = load_reconstruction(run, Settings.from_env())
    assert [s.side_effects for s in run.steps if s.kind == "tool"] == [
        "files", "files", "none", "files",
    ]  # fmt: skip
    assert {s.status for s in recon.steps} == {"ok"}
    blobs = Settings.from_env().home / "blobs"
    final = {v.path: v.blob for v in recon.versions}
    texts = {
        path: next(blobs.rglob(f"*{digest[4:]}*")).read_text()
        for path, digest in final.items()
        if digest
    }
    assert texts == {
        "src/b.py": "one\n",
        "a.py": 'A = 10\nB = 20\nNAME = "x"\n',
        "notes.txt": "new\n",
    }


def test_older_tool_names(log: Transcript) -> None:
    target = str(log.repo / "a.py")
    log.user("Edit")
    chunk = {"TargetContent": "B = 1", "ReplacementContent": "B = 2"}
    log.turn(
        ("replace_file_content", {"TargetFile": target, **chunk}),
        ("multi_replace_file_content",
         {"TargetFile": target, "ReplacementChunks": [
             {"TargetContent": "A = 1", "ReplacementContent": "A = 3"}]}),
        ("write_to_file", {"TargetFile": str(log.repo / "c.py"), "CodeContent": "c\n"}),
    )  # fmt: skip
    for _ in range(3):
        log.result()
    log.save()
    recon = load_reconstruction(load(), Settings.from_env())
    assert [(s.index, s.status) for s in recon.steps] == [(1, "ok"), (2, "ok"), (3, "ok")]


def test_results_that_cannot_be_matched_leave_the_edit_uncertain(log: Transcript) -> None:
    log.user("Edit")
    args = {"Path": str(log.repo / "a.py"), "Target": "B = 1", "Replacement": "B = 2"}
    log.turn(("edit_file", args), ("run_command", {"CommandLine": "sleep 100"}))
    log.result("Made 1 replacement")  # the background command never reported back
    log.save()
    run = load()
    assert run.steps[1].side_effects == "opaque"
    assert any("no final result" in w for w in run.diagnostics.warnings)


def test_workspace_without_the_index(log: Transcript, env: Path) -> None:
    (env / "antigravity" / "conversation_summaries.db").unlink()
    log.user("Look around")
    log.turn(("run_command", {"CommandLine": "ls", "Cwd": str(log.repo)}))
    log.result()
    log.save()
    assert load().cwd == str(log.repo)


def test_bisects_an_antigravity_session(log: Transcript) -> None:
    log.user("Edit")
    log.edit("a.py", "A = 1", "A = 2")
    log.edit("a.py", "B = 1", "B = 3")
    log.edit("a.py", 'NAME = "x"', 'NAME = "y"')
    log.save()
    out = _bisect(BisectInput(run=SESSION, test="grep -q 'B = 1' a.py"), no_progress)
    assert (out.result, out.first_bad_step) == ("found", 2)
    assert out.culprit is not None
    assert "-B = 1\n+B = 3" in out.culprit.diffs[0].diff
