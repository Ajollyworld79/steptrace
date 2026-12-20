import json
import shutil
import socket
import sys
import threading
import time
import webbrowser
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel
from typer.testing import CliRunner

from steptrace import api as api_module
from steptrace import auth as auth_module
from steptrace import server
from steptrace.api import COOKIE, create_app
from steptrace.auth import AuthStore
from steptrace.cli import build_cli
from steptrace.operations import Operation, OperationError, OperationRegistry, Progress
from steptrace.server import _available, serve

TOKEN = "t" * 43
HOST = "127.0.0.1:8765"
ORIGIN = "http://127.0.0.1:8765"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
GOOD = {"user": "ann", "password": "correct horse"}


@pytest.fixture(autouse=True)
def _cheap_hashes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real cost (128 MiB per hash) is checked in test_auth; here it only slows down."""
    monkeypatch.setattr(auth_module, "_SCRYPT", {"n": 2**4, "r": 8, "p": 1})


@pytest.fixture
def auth(tmp_path: Path) -> AuthStore:
    (tmp_path / "ui-token").write_text(TOKEN)
    return AuthStore(tmp_path)


@pytest.fixture
def client(registry: OperationRegistry, auth: AuthStore) -> TestClient:
    app = create_app(
        registry, auth=auth, allowed_hosts={HOST}, allowed_origins={ORIGIN}, static_dir=None
    )
    return TestClient(app, base_url=f"http://{HOST}")


def test_runs_operation_with_token(client: TestClient) -> None:
    resp = client.post("/api/ops/echo", json={"text": "hi", "times": 2}, headers=AUTH)
    assert resp.status_code == 200
    assert resp.json() == {"result": "hi hi"}


def test_rejects_missing_or_wrong_token(client: TestClient) -> None:
    assert client.post("/api/ops/echo", json={"text": "hi"}).status_code == 401
    bad = {"Authorization": "Bearer nope"}
    assert client.post("/api/ops/echo", json={"text": "hi"}, headers=bad).status_code == 401
    assert client.get("/api/ops").status_code == 401


def test_rejects_foreign_host_header(client: TestClient) -> None:
    # DNS rebinding: attacker.example resolves to 127.0.0.1 but keeps its Host header.
    headers = {**AUTH, "Host": "attacker.example:8765"}
    assert client.get("/api/ops", headers=headers).status_code == 400


def test_rejects_cross_origin_writes(client: TestClient) -> None:
    headers = {**AUTH, "Origin": "https://evil.example"}
    resp = client.post("/api/ops/echo", json={"text": "hi"}, headers=headers)
    assert resp.status_code == 403
    same_origin = {**AUTH, "Origin": ORIGIN}
    assert client.post("/api/ops/echo", json={"text": "hi"}, headers=same_origin).is_success


def test_validation_and_operation_errors(client: TestClient) -> None:
    assert client.post("/api/ops/echo", json={}, headers=AUTH).status_code == 422
    resp = client.post("/api/ops/echo", json={"text": "x", "times": 0}, headers=AUTH)
    assert resp.status_code == 400
    assert resp.json()["detail"] == "times must be at least 1"


def test_lists_operations_with_schemas(client: TestClient) -> None:
    resp = client.get("/api/ops", headers=AUTH)
    assert resp.status_code == 200
    [op] = resp.json()
    assert op["name"] == "echo"
    assert op["input_schema"]["required"] == ["text"]
    assert set(op["input_schema"]["properties"]) == {"text", "times", "shout", "suffix"}


def test_ui_root_reports_missing_build(client: TestClient) -> None:
    assert client.get("/").status_code == 503


def test_link_logs_the_browser_in_with_a_cookie(client: TestClient) -> None:
    login = client.get(f"/?token={TOKEN}&tab=x", follow_redirects=False)
    assert login.status_code == 303
    assert login.headers["location"] == "/?tab=x"  # the token leaves the address bar
    cookie = login.headers["set-cookie"].lower()
    assert "httponly" in cookie
    assert "samesite=strict" in cookie
    # The plain address works from now on, without the token.
    assert client.post("/api/ops/echo", json={"text": "hi"}).json() == {"result": "hi"}


def test_wrong_link_does_not_log_in(client: TestClient) -> None:
    resp = client.get("/?token=nope", follow_redirects=False)
    assert "set-cookie" not in resp.headers
    assert client.post("/api/ops/echo", json={"text": "hi"}).status_code == 401


def test_cookie_does_not_bypass_the_origin_check(client: TestClient) -> None:
    client.get(f"/?token={TOKEN}", follow_redirects=False)
    resp = client.post(
        "/api/ops/echo", json={"text": "hi"}, headers={"Origin": "https://evil.example"}
    )
    assert resp.status_code == 403


def test_there_is_no_default_password(client: TestClient) -> None:
    assert client.get("/api/auth").json() == {
        "logged_in": False,
        "password_set": False,
        "user": None,
    }
    for guess in ({"user": "admin", "password": "admin"}, GOOD):
        assert client.post("/api/login", json=guess).status_code == 409


def test_password_set_through_the_link_then_used_to_log_in(
    registry: OperationRegistry, client: TestClient
) -> None:
    # Only a browser that already has access may choose the password.
    assert client.post("/api/password", json=GOOD).status_code == 401
    client.get(f"/?token={TOKEN}", follow_redirects=False)
    assert client.post("/api/password", json=GOOD).status_code == 204
    assert client.get("/api/auth").json() == {
        "logged_in": True,
        "password_set": True,
        "user": "ann",
    }

    other = TestClient(client.app, base_url=f"http://{HOST}")
    assert other.post("/api/login", json={**GOOD, "password": "wrong one"}).status_code == 401
    assert other.post("/api/login", json={**GOOD, "user": "bob"}).status_code == 401
    assert other.post("/api/login", json=GOOD).status_code == 204
    assert other.post("/api/ops/echo", json={"text": "hi"}).json() == {"result": "hi"}
    other.post("/api/logout")
    assert other.post("/api/ops/echo", json={"text": "hi"}).status_code == 401


def test_changing_the_password_needs_the_current_one_and_logs_others_out(
    client: TestClient, auth: AuthStore
) -> None:
    auth.set_password("ann", "correct horse")
    other = TestClient(client.app, base_url=f"http://{HOST}")
    assert other.post("/api/login", json=GOOD).status_code == 204
    assert client.post("/api/login", json=GOOD).status_code == 204

    change = {"user": "ann", "password": "battery staple"}
    assert client.post("/api/password", json=change).status_code == 403
    assert client.post("/api/password", json={**change, "current": "nope"}).status_code == 403
    assert client.post("/api/password", json={**change, "current": "correct horse"}).is_success
    assert client.post("/api/ops/echo", json={"text": "hi"}).is_success
    assert other.post("/api/ops/echo", json={"text": "hi"}).status_code == 401
    # The old link no longer works either.
    other.get(f"/?token={TOKEN}", follow_redirects=False)
    assert other.post("/api/ops/echo", json={"text": "hi"}).status_code == 401


def test_short_passwords_are_refused(client: TestClient) -> None:
    client.get(f"/?token={TOKEN}", follow_redirects=False)
    resp = client.post("/api/password", json={"user": "ann", "password": "short"})
    assert resp.status_code == 422
    assert "at least 8" in resp.json()["detail"]


def test_repeated_wrong_passwords_lock_the_client_out(client: TestClient, auth: AuthStore) -> None:
    auth.set_password("ann", "correct horse")
    for _ in range(5):
        assert client.post("/api/login", json={**GOOD, "password": "guess"}).status_code == 401
    locked = client.post("/api/login", json=GOOD)
    assert locked.status_code == 429
    assert "try again" in locked.json()["detail"]


def test_network_mode_accepts_any_host_but_still_needs_a_login(
    registry: OperationRegistry, auth: AuthStore
) -> None:
    app = create_app(
        registry, auth=auth, allowed_hosts=None, allowed_origins=set(), static_dir=None
    )
    lan = TestClient(app, base_url="http://192.168.1.5:8770")
    assert lan.post("/api/ops/echo", json={"text": "hi"}).status_code == 401
    same_origin = {**AUTH, "Origin": "http://192.168.1.5:8770"}
    assert lan.post("/api/ops/echo", json={"text": "hi"}, headers=same_origin).is_success
    foreign = {**AUTH, "Origin": "https://evil.example"}
    assert lan.post("/api/ops/echo", json={"text": "hi"}, headers=foreign).status_code == 403


def test_secrets_survive_restarts_and_stay_private(tmp_path: Path) -> None:
    first = AuthStore(tmp_path).token()
    running = AuthStore(tmp_path)
    assert running.token() == first
    assert sys.platform == "win32" or (tmp_path / "ui-token").stat().st_mode & 0o777 == 0o600
    # `steptrace password` in another process: the running server notices.
    AuthStore(tmp_path).set_password("ann", "correct horse")
    assert running.token() != first
    assert running.check("ann", "correct horse")
    assert sys.platform == "win32" or (tmp_path / "ui-auth.json").stat().st_mode & 0o777 == 0o600
    assert "correct horse" not in (tmp_path / "ui-auth.json").read_text()


def test_password_command_sets_the_login(env: Path, registry: OperationRegistry) -> None:
    result = CliRunner().invoke(
        build_cli(registry), ["password", "--user", "ann"], input="correct horse\ncorrect horse\n"
    )
    assert result.exit_code == 0, result.output
    assert AuthStore(env / "home").check("ann", "correct horse")


def test_serving_to_the_network_needs_a_password(env: Path, registry: OperationRegistry) -> None:
    with pytest.raises(OperationError, match="steptrace password"):
        serve(registry, host="0.0.0.0", open_browser=False)  # noqa: S104


def test_ui_from_a_checkout_without_node_explains_what_is_missing(
    env: Path, registry: OperationRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "STATIC_DIR", env / "not-built")
    monkeypatch.setattr(shutil, "which", lambda _: None)
    with pytest.raises(OperationError, match=r"Node\.js 24"):
        serve(registry, open_browser=False)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such leftover state")
def test_a_restart_keeps_the_port_while_a_browser_holds_old_connections() -> None:
    """A browser with the UI open keeps its connections after the server stops; the
    restarted server must still get the same port, or the open tab's address breaks."""
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    browser = socket.create_connection(("127.0.0.1", port))
    served, _ = listener.accept()
    assert not _available("127.0.0.1", port)  # a running server
    served.close()  # the server stops first; the browser has not closed its side
    listener.close()
    try:
        assert _available("127.0.0.1", port)
    finally:
        browser.close()


def _app_for(registry: OperationRegistry, auth: AuthStore, **kwargs: Any) -> FastAPI:
    return create_app(
        registry,
        auth=auth,
        allowed_hosts={HOST},
        allowed_origins={ORIGIN},
        static_dir=None,
        **kwargs,
    )


def _browser(app: Any, session: str | None = None) -> TestClient:
    browser = TestClient(app, base_url=f"http://{HOST}")
    if session is not None:
        browser.cookies.set(COOKIE, session)
    return browser


def _login_with_token(browser: TestClient) -> str:
    browser.get(f"/?token={TOKEN}", follow_redirects=False)
    session = browser.cookies[COOKIE]
    assert session != TOKEN
    return session


def test_the_cookie_holds_a_session_not_the_master_token(client: TestClient) -> None:
    session = _login_with_token(client)
    assert TOKEN not in session
    assert client.get("/api/ops").is_success
    # The cookie is no substitute for the token anywhere else.
    assert _browser(client.app, TOKEN).get("/api/ops").status_code == 401


def test_logging_out_makes_the_cookie_useless(registry: OperationRegistry, auth: AuthStore) -> None:
    app = _app_for(registry, auth)
    browser = _browser(app)
    session = _login_with_token(browser)
    assert browser.post("/api/logout").status_code == 204

    stolen = _browser(app, session)  # a copy of the cookie taken before logging out
    assert stolen.get("/api/ops").status_code == 401
    # Another browser's session is not touched.
    mine = _browser(app)
    _login_with_token(mine)
    _browser(app, session).post("/api/logout")
    assert mine.get("/api/ops").is_success


def test_a_login_survives_a_restart(
    registry: OperationRegistry, auth: AuthStore, tmp_path: Path
) -> None:
    session = _login_with_token(_browser(_app_for(registry, auth)))
    sessions = tmp_path / "ui-sessions.json"
    assert sys.platform == "win32" or sessions.stat().st_mode & 0o777 == 0o600
    assert session not in (tmp_path / "ui-sessions.json").read_text()

    restarted = _browser(_app_for(registry, AuthStore(tmp_path)), session)
    assert restarted.get("/api/ops").is_success


def test_deleting_the_token_file_ends_every_session(
    registry: OperationRegistry, auth: AuthStore, tmp_path: Path
) -> None:
    app = _app_for(registry, auth)
    browser = _browser(app)
    session = _login_with_token(browser)
    (tmp_path / "ui-token").unlink()
    assert browser.get("/api/ops").status_code == 401
    assert (
        _browser(_app_for(registry, AuthStore(tmp_path)), session).get("/api/ops").status_code
        == 401
    )


def test_a_password_set_in_the_terminal_ends_running_sessions(
    registry: OperationRegistry, auth: AuthStore, tmp_path: Path
) -> None:
    browser = _browser(_app_for(registry, auth))
    _login_with_token(browser)
    AuthStore(tmp_path).set_password("ann", "correct horse")  # `steptrace password`
    assert browser.get("/api/ops").status_code == 401


def test_the_master_token_keeps_working_for_scripts_and_background_servers(
    client: TestClient,
) -> None:
    assert client.get("/api/ops", headers=AUTH).is_success
    resp = client.get(f"/?token={TOKEN}", follow_redirects=False)
    assert resp.status_code == 303
    assert client.get("/api/ops").is_success
    wrong = TestClient(client.app, base_url=f"http://{HOST}")
    assert wrong.get(f"/?token={'x' * 43}", follow_redirects=False).status_code != 303
    assert wrong.get("/api/ops").status_code == 401


def test_a_login_link_works_once(registry: OperationRegistry, auth: AuthStore) -> None:
    app = _app_for(registry, auth)
    link = auth.new_login_link()
    first = _browser(app)
    resp = first.get(f"/?token={link}&x=1", follow_redirects=False)
    assert (resp.status_code, resp.headers["location"]) == (303, "/?x=1")
    assert first.get("/api/ops").is_success
    second = _browser(app)
    second.get(f"/?token={link}", follow_redirects=False)
    assert second.get("/api/ops").status_code == 401
    # A link is no bearer token either.
    assert (
        second.get(
            "/api/ops", headers={"Authorization": f"Bearer {auth.new_login_link()}"}
        ).status_code
        == 401
    )


def _capture_serve(
    monkeypatch: pytest.MonkeyPatch,
    registry: OperationRegistry,
    *,
    host: str = "127.0.0.1",
    open_browser: bool = False,
) -> tuple[FastAPI, dict[str, Any], list[str]]:
    """Runs `serve` up to starting uvicorn: the app, uvicorn's arguments, the opened URLs."""
    run: dict[str, Any] = {}
    opened: list[str] = []
    monkeypatch.setattr(server, "_ensure_ui", lambda console: None)
    monkeypatch.setattr(webbrowser, "open", opened.append)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: run.update(app=app, **kw))
    serve(registry, host=host, port=0, open_browser=open_browser)
    return run.pop("app"), run, opened


@contextmanager
def _listening(app: FastAPI, options: dict[str, Any]) -> Iterator[None]:
    """The app on a real socket, started with the options `serve` gave uvicorn."""
    srv = uvicorn.Server(uvicorn.Config(app, **options))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not srv.started and time.monotonic() < deadline:
        time.sleep(0.01)
    assert srv.started
    try:
        yield
    finally:
        srv.should_exit = True
        thread.join(10)


def test_spoofed_forwarded_for_does_not_reset_the_lockout(
    env: Path, registry: OperationRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    AuthStore(env / "home").set_password("ann", "correct horse")
    app, options, _ = _capture_serve(monkeypatch, registry)
    login = f"http://127.0.0.1:{options['port']}/api/login"
    with _listening(app, options), httpx.Client(trust_env=False) as web:
        for i in range(auth_module.MAX_FAILURES):
            spoofed = {"X-Forwarded-For": f"203.0.113.{i}"}
            wrong = web.post(login, json={**GOOD, "password": "guess"}, headers=spoofed)
            assert wrong.status_code == 401
        fresh_address = {"X-Forwarded-For": "203.0.113.200"}
        assert web.post(login, json=GOOD, headers=fresh_address).status_code == 429


def test_a_wrong_user_and_a_wrong_password_are_the_same_failure(
    client: TestClient, auth: AuthStore
) -> None:
    auth.set_password("ann", "correct horse")
    attempts = [
        {"user": "nobody", "password": "correct horse"},
        {"user": "ann", "password": "guess"},
    ]
    for i in range(auth_module.MAX_FAILURES):
        resp = client.post("/api/login", json=attempts[i % 2])
        assert (resp.status_code, resp.json()) == (
            401,
            {"detail": "Wrong user name or password."},
        )
    assert client.post("/api/login", json=GOOD).status_code == 429


def test_guesses_from_many_addresses_are_slowed_down_together(
    registry: OperationRegistry, auth: AuthStore
) -> None:
    auth.set_password("ann", "correct horse")
    app = _app_for(registry, auth)
    for i in range(auth_module.GLOBAL_FREE_FAILURES + 1):
        botnet = TestClient(app, base_url=f"http://{HOST}", client=(f"198.51.100.{i}", 5000))
        assert botnet.post("/api/login", json={**GOOD, "password": "guess"}).status_code == 401
    newcomer = TestClient(app, base_url=f"http://{HOST}", client=("192.0.2.7", 5000))
    assert newcomer.post("/api/login", json=GOOD).status_code == 429


def test_the_browser_is_opened_with_a_link_that_works_once(
    env: Path, registry: OperationRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, options, opened = _capture_serve(monkeypatch, registry, open_browser=True)
    master = AuthStore(env / "home").token()
    (url,) = opened  # what the process list shows
    assert master not in url
    assert "proxy_headers" in options

    host = f"127.0.0.1:{options['port']}"
    path = url.removeprefix(f"http://{host}")
    browser = TestClient(app, base_url=f"http://{host}")
    assert browser.get(path, follow_redirects=False).status_code == 303
    assert browser.get("/api/ops").is_success
    assert master not in browser.cookies[COOKIE]

    again = TestClient(app, base_url=f"http://{host}")
    again.get(path, follow_redirects=False)
    assert again.get("/api/ops").status_code == 401


def test_without_a_browser_the_printed_link_carries_the_master_token(
    env: Path,
    registry: OperationRegistry,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """For a server left running in the background, which nobody opens within two minutes."""
    app, options, opened = _capture_serve(monkeypatch, registry)
    master = AuthStore(env / "home").token()
    assert opened == []
    assert f"?token={master}" in capsys.readouterr().err.replace("\n", "")
    host = f"127.0.0.1:{options['port']}"
    browser = TestClient(app, base_url=f"http://{host}")
    browser.get(f"/?token={master}", follow_redirects=False)
    assert browser.get("/api/ops").is_success


def _has_ipv6_loopback() -> bool:
    try:
        with socket.socket(socket.AF_INET6) as sock:
            sock.bind(("::1", 0))
    except OSError:
        return False
    return True


@pytest.mark.skipif(not _has_ipv6_loopback(), reason="no IPv6 loopback on this machine")
def test_serving_on_ipv6_loopback_accepts_its_own_address(
    env: Path, registry: OperationRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, options, _ = _capture_serve(monkeypatch, registry, host="::1")
    browser = TestClient(app, base_url=f"http://[::1]:{options['port']}")
    assert browser.get("/api/auth").status_code == 200
    foreign = TestClient(app, base_url=f"http://[::2]:{options['port']}")
    assert foreign.get("/api/auth").status_code == 400


def test_interactive_docs_and_schema_are_not_served(
    registry: OperationRegistry, auth: AuthStore, tmp_path: Path
) -> None:
    ui = tmp_path / "ui"
    ui.mkdir()
    (ui / "index.html").write_text("<title>ui</title>")
    for static_dir in (None, ui):
        app = create_app(
            registry,
            auth=auth,
            allowed_hosts={HOST},
            allowed_origins=set(),
            static_dir=static_dir,
        )
        browser = _browser(app)
        _login_with_token(browser)
        for path in ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"):
            assert browser.get(path).status_code == 404, path


SECRET = "s3cretpw99"
LEAKY_URL = f"https://bot:{SECRET}@git.example/x.git"


class _Nothing(BaseModel):
    pass


def _fails(args: _Nothing, progress: Progress) -> _Nothing:
    raise OperationError(f"git clone {LEAKY_URL} failed")


def _crashes(args: _Nothing, progress: Progress) -> _Nothing:
    raise RuntimeError(f"connecting to {LEAKY_URL}")


@pytest.fixture
def failing(auth: AuthStore) -> TestClient:
    registry = OperationRegistry()
    for name, run in (("fails", _fails), ("crashes", _crashes)):
        registry.add(
            Operation(name=name, summary=name, input_model=_Nothing, output_model=_Nothing, run=run)
        )
    return TestClient(_app_for(registry, auth), base_url=f"http://{HOST}")


def _events(client: TestClient, name: str) -> list[tuple[str, dict[str, Any]]]:
    job = client.post(f"/api/jobs/{name}", json={}, headers=AUTH).json()["id"]
    with client.stream("GET", f"/api/jobs/{job}/events", headers=AUTH) as resp:
        body = "".join(resp.iter_text())
    return [
        (block.split("\n")[0].removeprefix("event: "), json.loads(block.split("\n")[1][6:]))
        for block in body.strip().split("\n\n")
        if block.startswith("event:")
    ]


def test_error_text_from_operations_is_redacted(failing: TestClient) -> None:
    resp = failing.post("/api/ops/fails", json={}, headers=AUTH)
    assert resp.status_code == 400
    assert SECRET not in resp.text
    assert "git clone" in resp.json()["detail"]


@pytest.mark.parametrize("name", ["fails", "crashes"])
def test_error_text_from_jobs_is_redacted(failing: TestClient, name: str) -> None:
    ((kind, payload),) = _events(failing, name)
    assert kind == "error"
    assert SECRET not in payload["detail"]
    assert "[REDACTED]" in payload["detail"]


def test_finished_jobs_are_dropped_after_a_while(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(text: str) -> str:
        job = client.post("/api/jobs/echo", json={"text": text}, headers=AUTH).json()["id"]
        with client.stream("GET", f"/api/jobs/{job}/events", headers=AUTH) as resp:
            assert "event: result" in "".join(resp.iter_text())
        return str(job)

    first = run("one")
    assert client.get(f"/api/jobs/{first}/events", headers=AUTH).is_success  # still replayable
    monkeypatch.setattr(api_module, "JOB_KEEP_SECONDS", 0.0)
    second = run("two")  # starting a job clears the old finished ones
    assert client.get(f"/api/jobs/{first}/events", headers=AUTH).status_code == 404
    assert client.get(f"/api/jobs/{second}/events", headers=AUTH).is_success
