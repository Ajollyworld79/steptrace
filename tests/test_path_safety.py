"""Log-supplied paths and ids must not reach outside the repository or ~/.steptrace."""

import json
import os
import stat
from pathlib import Path

import pytest

from steptrace.bisect import Workdir, build_states
from steptrace.blobs import BlobStore
from steptrace.gitrepo import Repo
from steptrace.operations import OperationError
from steptrace.operations import no_progress as _noop
from steptrace.reconstruct import FileVersion, Reconstruction, load_reconstruction, relative_to_repo
from steptrace.state_ops import CheckoutInput, _checkout
from steptrace.store import Settings, inside, list_runs, load_run, safe_name
from tests.fixtures import CLAUDE_SESSION, write_claude_session
from tests.gitutil import git, make_repo

posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX permissions and symlinks")


def _all_files(root: Path) -> set[str]:
    return {p.name for p in root.rglob("*") if p.is_file()}


def test_relative_rejects_paths_that_leave_the_root(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    assert relative_to_repo(f"{root}/../../x", root) is None
    assert relative_to_repo(f"{root}/a/../../x", root) is None
    assert relative_to_repo(str(tmp_path / "other" / "x"), root) is None
    assert relative_to_repo(f"{root}/a/../b.py", root) == "b.py"


def test_traversing_log_path_is_outside_repo_and_never_written(env: Path) -> None:
    repo = env / "proj"
    make_repo(repo)
    path = write_claude_session(env / "claude" / "projects", cwd=str(repo))
    logged = json.dumps(str(repo))[1:-1]  # the repo path as written in the JSON log
    path.write_text(
        path.read_text().replace(f"{logged}/new.py", f"{logged}/../../escape.py"),
        encoding="utf-8",
    )

    out = _checkout(CheckoutInput(run="1111", at=5), _noop)

    assert any("escape.py" in p for p in out.outside_repo)
    assert "escape.py" not in out.written
    assert "escape.py" not in _all_files(env.parent)


@posix_only
def test_symlinked_folder_cannot_redirect_a_checkout_write(env: Path) -> None:
    repo = env / "proj"
    make_repo(repo)
    outside = env / "outside"
    outside.mkdir()
    (repo / "link").symlink_to(outside)  # committed, so the clone has it too
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "link")
    path = write_claude_session(env / "claude" / "projects", cwd=str(repo))
    path.write_text(path.read_text().replace(f"{repo}/new.py", f"{repo}/link/new.py"))

    out = _checkout(CheckoutInput(run="1111", at=5, dir=str(env / "co")), _noop)

    assert "link/new.py" in out.unknown
    assert not (outside / "new.py").exists()


@posix_only
def test_symlinked_folder_cannot_redirect_a_bisect_write(env: Path) -> None:
    repo = env / "proj"
    base = make_repo(repo)
    outside = env / "outside"
    outside.mkdir()
    blobs = BlobStore(env / "blobs")
    recon = Reconstruction(
        run_id="r", repo=str(repo), located_by="session cwd", base_commit=base, base_note="",
        versions=[FileVersion(step=3, path="link/new.py", blob=blobs.put("pwned\n"))],
        checks=[], steps=[], outside_repo=[],
    )  # fmt: skip
    workdir = Workdir(env / "work", Repo(repo), recon, blobs)
    (env / "work" / "link").symlink_to(outside)

    with pytest.raises(OperationError, match="outside the bisect clone"):
        workdir.switch(build_states(recon)[1])

    assert not (outside / "new.py").exists()


def test_inside_follows_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    assert inside(root, root / "a" / "b.txt")
    assert not inside(root, root / ".." / "x")
    if os.name == "posix":
        (root / "l").symlink_to(tmp_path)
        assert not inside(root, root / "l" / "x")


@pytest.mark.parametrize("value", ["../../etc/x", "a/b", "/abs", "..", ".hidden", "", "a b"])
def test_safe_name_never_leaves_the_folder(value: str) -> None:
    name = safe_name(value)
    assert name
    assert "/" not in name
    assert "\\" not in name
    assert not name.startswith(".")


def test_safe_name_keeps_plain_ids() -> None:
    assert safe_name("0199-abc_DEF.1") == "0199-abc_DEF.1"


def test_crafted_session_id_stays_in_home(env: Path) -> None:
    repo = env / "proj"
    make_repo(repo)
    path = write_claude_session(env / "claude" / "projects", cwd=str(repo))
    path.write_text(path.read_text().replace(CLAUDE_SESSION, "../../evil"))
    settings = Settings.from_env()

    run = load_run(settings, list_runs(settings)[0])
    assert run.session_id == "../../evil"
    load_reconstruction(run, settings)

    cached = list((env / "home" / "cache" / "recon").iterdir())
    assert len(cached) == 1
    assert "evil" not in cached[0].name
    assert not (env / "home" / "evil.json").exists()
    assert not (env / "claude" / "evil.json").exists()


@posix_only
def test_home_and_new_files_are_private(env: Path) -> None:
    home = env / "home"
    home.mkdir()
    home.chmod(0o755)
    os.umask(0o077)

    settings = Settings.from_env()
    (settings.home / "f").write_text("x")

    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    assert stat.S_IMODE((home / "f").stat().st_mode) == 0o600


@posix_only
def test_cli_main_sets_a_private_umask(monkeypatch: pytest.MonkeyPatch) -> None:
    import steptrace.cli as cli

    old = os.umask(0o022)
    try:
        monkeypatch.setattr(cli, "build_cli", lambda _registry: lambda: None)
        cli.main()
        assert os.umask(old) == 0o077
    finally:
        os.umask(old)
