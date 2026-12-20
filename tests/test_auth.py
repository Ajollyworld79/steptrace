import base64
import hashlib
import json
import sys
from pathlib import Path

import pytest

from steptrace import auth as auth_module
from steptrace.auth import (
    GLOBAL_FREE_FAILURES,
    MAX_FAILURES,
    AuthStore,
)


def test_new_hashes_are_expensive_and_older_ones_still_verify(tmp_path: Path) -> None:
    AuthStore(tmp_path).set_password("ann", "correct horse")
    stored = json.loads((tmp_path / "ui-auth.json").read_text())["scrypt"]
    assert (stored["n"], stored["r"], stored["p"]) == (2**17, 8, 1)

    # A password stored before the cost was raised keeps working with its own parameters.
    salt = bytes(range(16))
    legacy = hashlib.scrypt(b"old password", salt=salt, n=2**14, r=8, p=1)
    record = {
        "salt": base64.b64encode(salt).decode(),
        "hash": base64.b64encode(legacy).decode(),
        "n": 2**14,
        "r": 8,
        "p": 1,
    }
    (tmp_path / "ui-auth.json").write_text(json.dumps({"user": "bob", "scrypt": record}))
    store = AuthStore(tmp_path)
    assert store.check("bob", "old password")
    assert not store.check("bob", "new password")


@pytest.fixture
def fast_scrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth_module, "_SCRYPT", {"n": 2**4, "r": 8, "p": 1})


@pytest.mark.usefixtures("fast_scrypt")
def test_an_unknown_user_costs_the_same_hash_as_a_wrong_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = AuthStore(tmp_path)
    store.set_password("ann", "correct horse")
    hashed: list[bytes] = []
    real = auth_module._scrypt

    def counting(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
        hashed.append(salt)
        return real(password, salt, n, r, p)

    monkeypatch.setattr(auth_module, "_scrypt", counting)
    assert not store.check("nobody", "correct horse")
    assert not store.check("ann", "wrong password")
    assert not store.check("nobody", "wrong password")
    assert store.check("ann", "correct horse")
    assert len(hashed) == 4
    assert len(set(hashed)) == 1  # the stored salt each time, never a shortcut


def test_without_any_password_a_login_still_hashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hashed: list[str] = []

    def fake(password: str, *_: object) -> bytes:
        hashed.append(password)
        return b""

    monkeypatch.setattr(auth_module, "_scrypt", fake)
    assert not AuthStore(tmp_path).check("ann", "anything")
    assert hashed == ["anything"]


def test_wrong_passwords_from_many_addresses_slow_everyone_down() -> None:
    store = AuthStore.in_memory("t")
    for i in range(GLOBAL_FREE_FAILURES):
        assert store.locked(f"10.0.0.{i}") == 0.0
        store.record(f"10.0.0.{i}", ok=False)
    # No address has failed more than once, yet a new one is held back too.
    assert store.locked("10.9.9.9") == 0.0
    store.record("10.9.9.9", ok=False)
    first = store.locked("10.8.8.8")
    assert 0.0 < first <= 1.0
    for i in range(2):
        store.record(f"10.1.1.{i}", ok=False)
    assert 2.0 < store.locked("10.8.8.8") <= 4.0  # it doubles with every further failure

    store.record("10.7.7.7", ok=True)
    assert store.locked("10.8.8.8") == 0.0


def test_a_clients_own_lockout_still_applies() -> None:
    store = AuthStore.in_memory("t")
    for _ in range(MAX_FAILURES):
        store.record("10.0.0.1", ok=False)
    assert store.locked("10.0.0.1") > 0
    assert store.locked("10.0.0.2") == 0.0


def test_the_table_of_failing_clients_stays_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth_module, "MAX_TRACKED_CLIENTS", 20)
    store = AuthStore.in_memory("t")
    for i in range(100):
        store.record(f"10.0.0.{i}", ok=False)
    assert len(store._failures) <= 20
    assert "10.0.0.99" in store._failures  # the newest are kept


def test_sessions_are_stored_hashed_and_expire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = AuthStore(tmp_path)
    session = store.new_session()
    assert store.session_valid(session)
    assert not store.session_valid("not a session")
    assert not store.session_valid("")
    path = tmp_path / "ui-sessions.json"
    assert sys.platform == "win32" or path.stat().st_mode & 0o777 == 0o600
    assert session not in path.read_text()
    assert AuthStore(tmp_path).session_valid(session)  # a restart keeps it

    monkeypatch.setattr(auth_module, "SESSION_SECONDS", -1.0)
    assert not store.session_valid(store.new_session())


def test_login_links_work_once_and_expire(monkeypatch: pytest.MonkeyPatch) -> None:
    store = AuthStore.in_memory("t")
    link = store.new_login_link()
    assert link != store.token()
    assert not store.use_login_link("guess")
    assert store.use_login_link(link)
    assert not store.use_login_link(link)

    monkeypatch.setattr(auth_module, "LINK_SECONDS", -1.0)
    assert not store.use_login_link(store.new_login_link())
