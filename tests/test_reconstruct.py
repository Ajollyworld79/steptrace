"""Rebuilding files against real git repositories (self-healing layers 3 and 4)."""

import json
from pathlib import Path

import pytest

from steptrace.operations import OperationError
from steptrace.operations import no_progress as _noop
from steptrace.reconstruct import Reconstruction, load_reconstruction
from steptrace.state_ops import (
    CheckoutInput,
    DoctorInput,
    VerifyInput,
    _checkout,
    _doctor,
    _verify,
)
from steptrace.store import Settings, load_run, resolve
from tests.fixtures import (
    CLAUDE_SESSION,
    _assistant,
    _user,
    write_claude_session,
    write_codex_session,
)
from tests.gitutil import BASE_FILES, make_repo
from tests.gitutil import git as _git


def recon_for(ref: str, repo: str | None = None) -> Reconstruction:
    settings = Settings.from_env()
    return load_reconstruction(load_run(settings, resolve(settings, ref)), settings, repo)


def statuses(recon: Reconstruction) -> dict[int, str]:
    return {s.index: s.status for s in recon.steps}


def final_files(recon: Reconstruction, home: Path) -> dict[str, str | None]:
    from steptrace.blobs import BlobStore

    blobs = BlobStore(home / "blobs")
    latest = {v.path: v for v in recon.versions}
    return {p: blobs.get(v.blob) if v.blob else None for p, v in latest.items()}


class TestClaude:
    def test_rebuilds_and_checks_patches(self, env: Path) -> None:
        repo = env / "proj"
        make_repo(repo)
        write_claude_session(env / "claude" / "projects", cwd=str(repo))

        recon = recon_for("1111")

        assert recon.located_by == "session cwd"
        assert recon.base_commit == _git(repo, "rev-parse", "HEAD")
        assert final_files(recon, env / "home") == {"parser.py": "a\nc\nd\n", "new.py": "x\ny\n"}
        # The fixture's Edit logs originalFile, so its before-state is checked too.
        assert [(c.step, c.kind, c.ok) for c in recon.checks] == [
            (3, "before", True),
            (3, "patch", True),
        ]
        assert statuses(recon) == {3: "ok", 4: "opaque", 5: "ok"}

    def test_file_history_backup_confirms_or_corrects(self, env: Path) -> None:
        repo = env / "proj"
        make_repo(repo)
        backups = env / "claude" / "file-history" / CLAUDE_SESSION
        backups.mkdir(parents=True)
        (backups / "p@v1").write_text("a\nb\n", newline="")  # matches the base: confirmed
        (backups / "p@v2").write_text("changed by a script\n", newline="")  # differs
        snapshot = {
            "type": "file-history-snapshot",
            "messageId": "u2",
            "snapshot": {
                "messageId": "u2",
                "timestamp": "2026-12-01T09:00:20Z",
                "trackedFileBackups": {
                    "parser.py": {
                        "backupFileName": "p@v2",
                        "version": 2,
                        "backupTime": "2026-12-01T09:00:20Z",
                    }
                },
            },
        }
        delta = {
            "type": "file-history-delta",
            "trackingPath": "parser.py",
            "backup": {
                "backupFileName": "p@v1",
                "version": 1,
                "backupTime": "2026-12-01T09:00:03Z",
            },
        }
        write_claude_session(env / "claude" / "projects", cwd=str(repo), extra=[delta, snapshot])

        recon = recon_for("1111")

        backup_checks = [(c.step, c.ok) for c in recon.checks if c.kind == "backup"]
        assert backup_checks == [(3, True), (None, False)]
        failed = next(c for c in recon.checks if not c.ok)
        assert "#4" in failed.detail  # the Bash step is named as the likely culprit
        assert statuses(recon)[4] == "opaque"

    def test_moved_repo_is_found_by_name_and_remembered(self, env: Path) -> None:
        repo = env / "moved" / "proj"
        make_repo(repo)
        write_claude_session(env / "claude" / "projects", cwd=str(env / "gone" / "proj"))

        recon = recon_for("1111")

        assert recon.located_by == "found by name"
        assert recon.repo == str(repo.resolve())
        remembered = json.loads((env / "home" / "repos.json").read_text())
        assert remembered == {str(env / "gone" / "proj"): str(repo.resolve())}

    def test_wrong_explicit_repo_is_rejected(self, env: Path) -> None:
        other = env / "other"
        other.mkdir()
        _git(other, "init", "-q")
        write_claude_session(env / "claude" / "projects", cwd=str(env / "gone" / "proj"))
        with pytest.raises(OperationError, match="does not contain"):
            recon_for("1111", repo=str(other))

    def test_missing_patch_falls_back_to_unknown_until_full_content(self, env: Path) -> None:
        """Self-healing layer 4 with drift: a renamed structuredPatch field."""
        repo = env / "proj"
        make_repo(repo)
        log = write_claude_session(env / "claude" / "projects", cwd=str(repo))
        log.write_text(log.read_text().replace('"structuredPatch"', '"structuredPatchV2"'))
        rewrite = _assistant("w1", "u2", "00:20", {
            "type": "tool_use", "id": "t9", "name": "Write",
            "input": {"file_path": f"{repo}/parser.py", "content": "fresh\n"},
        })  # fmt: skip
        result = _user(
            "w2",
            "w1",
            "00:21",
            [{"type": "tool_result", "tool_use_id": "t9", "content": "ok"}],
            toolUseResult={"type": "update", "filePath": f"{repo}/parser.py", "content": "fresh\n"},
        )
        with log.open("a") as f:
            f.write(json.dumps(rewrite) + "\n" + json.dumps(result) + "\n")

        run = load_run(Settings.from_env(), resolve(Settings.from_env(), "1111"))
        assert run.diagnostics.unknown_fields == {"user": ["newField"]}
        recon = recon_for("1111")

        assert statuses(recon)[3] == "uncertain"
        edit_version = next(v for v in recon.versions if v.step == 3)
        assert not edit_version.known
        assert final_files(recon, env / "home")["parser.py"] == "fresh\n"


class TestCodex:
    def test_rebuilds_add_delete_move(self, env: Path) -> None:
        repo = env / "proj"
        commit = make_repo(repo)
        write_codex_session(env / "codex", cwd=str(repo), commit=commit)

        recon = recon_for("2222")

        assert final_files(recon, env / "home") == {
            "a.py": "y\n",
            "b.py": "1\n2\n3\n",
            "c.py": None,
            "d.py": None,
            "e.py": "d\n",
        }
        assert not [c for c in recon.checks if not c.ok]
        assert statuses(recon)[8] == "opaque"  # apply_patch without a FileChange record

    def test_unlogged_change_is_detected_and_attributed(self, env: Path) -> None:
        repo = env / "proj"
        commit = make_repo(repo, {**BASE_FILES, "a.py": "something else\n"})
        write_codex_session(env / "codex", cwd=str(repo), commit=commit)

        recon = recon_for("2222")

        [failed] = [c for c in recon.checks if not c.ok]
        assert (failed.step, failed.kind, failed.path) == (3, "patch", "a.py")
        assert statuses(recon)[3] == "mismatch"
        assert not next(v for v in recon.versions if v.path == "a.py").known

    def test_file_missing_from_base_is_uncertain_not_a_mismatch(self, env: Path) -> None:
        repo = env / "proj"
        files = {k: v for k, v in BASE_FILES.items() if k != "a.py"}  # e.g. a gitignored .env
        commit = make_repo(repo, files)
        write_codex_session(env / "codex", cwd=str(repo), commit=commit)

        recon = recon_for("2222")

        assert statuses(recon)[3] == "uncertain"
        assert not [c for c in recon.checks if not c.ok]

    def test_session_outside_git_is_explained(self, env: Path) -> None:
        write_codex_session(env / "codex", commit="")
        with pytest.raises(OperationError, match="outside a git repository"):
            recon_for("2222")

    def test_commit_from_log_is_never_passed_as_an_option(self, env: Path) -> None:
        repo = env / "proj"
        make_repo(repo)
        write_codex_session(env / "codex", cwd=str(repo), commit="--upload-pack=touch /tmp/x")
        with pytest.raises(OperationError, match="Could not find"):
            recon_for("2222")


class TestCheckout:
    def test_checkout_at_steps_and_safe_replacement(self, env: Path) -> None:
        repo = env / "proj"
        make_repo(repo)
        write_claude_session(env / "claude" / "projects", cwd=str(repo))
        dest = env / "co"

        early = _checkout(CheckoutInput(run="1111", at=3, dir=str(dest)), _noop)
        assert (dest / "parser.py").read_text() == "a\nc\nd\n"
        assert not (dest / "new.py").exists()
        assert early.written == ["parser.py"]
        assert _git(dest, "diff", "--name-only") == "parser.py"
        assert _git(repo, "status", "--porcelain") == ""  # the user's repo is untouched

        late = _checkout(CheckoutInput(run="1111", at=10, dir=str(dest)), _noop)
        assert (dest / "new.py").read_text() == "x\ny\n"
        assert late.attention == []  # nothing failed; the Bash step is only opaque
        assert late.opaque_steps == 1

        foreign = env / "mine"
        foreign.mkdir()
        (foreign / "keep.txt").write_text("x")
        with pytest.raises(OperationError, match="not empty"):
            _checkout(CheckoutInput(run="1111", at=3, dir=str(foreign)), _noop)
        assert (foreign / "keep.txt").exists()

    def test_unknown_files_are_reported(self, env: Path) -> None:
        repo = env / "proj"
        commit = make_repo(repo, {**BASE_FILES, "a.py": "something else\n"})
        write_codex_session(env / "codex", cwd=str(repo), commit=commit)
        out = _checkout(CheckoutInput(run="2222", at=12, dir=str(env / "co")), _noop)
        assert out.unknown == ["a.py"]
        assert (env / "co" / "a.py").read_text() == "something else\n"  # left as in base


def test_verify_and_doctor_summaries(env: Path) -> None:
    repo = env / "proj"
    commit = make_repo(repo)
    write_codex_session(env / "codex", cwd=str(repo), commit=commit)
    write_claude_session(env / "claude" / "projects", cwd=str(repo))

    verified = _verify(VerifyInput(run="2222"), _noop)
    assert (verified.summary.failed_checks, verified.summary.unknown_files) == (0, 0)

    doctor = _doctor(DoctorInput(verify=True), _noop)
    assert {r.agent: r.rebuild for r in doctor.rows} == {"codex": "ok", "claude-code": "ok"}
    dumped = doctor.model_dump_json()
    assert str(repo) not in dumped
    assert "Parser fix" not in dumped  # shareable: no titles or paths
