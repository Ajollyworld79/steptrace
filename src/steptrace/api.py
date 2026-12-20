"""FastAPI app generated from the operations registry.

The server is local-only but still guards the agent logs it can read: every /api request
needs a logged-in browser session or the master token (see `auth`), the Host header must be
the loopback address the server was started on (DNS rebinding), and browser writes must come
from an allowed Origin (CSRF). Error text goes through `redact_text` like everything else.
"""

import asyncio
import inspect
import json
import secrets
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ValidationError

from steptrace import __version__
from steptrace.auth import AuthStore, PasswordError
from steptrace.operations import (
    AnyOperation,
    OperationError,
    OperationRegistry,
    no_progress,
)
from steptrace.redact import redact_text

STATIC_DIR = Path(__file__).parent / "web" / "static"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
COOKIE = "steptrace_session"
"""Holds a session id (not the master token) once a browser has logged in, so the plain
address works afterwards. It is HttpOnly and SameSite=Strict: other sites cannot read it or
make the browser send it."""
COOKIE_MAX_AGE = 365 * 24 * 3600
JOB_KEEP_SECONDS = 1800.0
"""How long a finished job's events stay available to reconnect to."""


def _equal(given: str, expected: str) -> bool:
    return secrets.compare_digest(given.encode(), expected.encode())


class OperationInfo(BaseModel):
    name: str
    summary: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    long_running: bool = False


class JobStarted(BaseModel):
    id: str


class AuthStatus(BaseModel):
    logged_in: bool
    password_set: bool
    """Whether the login window can be used; without a password only the printed link works."""
    user: str | None = None
    """Only told to a browser that is logged in."""


class LoginInput(BaseModel):
    user: str
    password: str


class PasswordInput(BaseModel):
    user: str
    password: str
    current: str | None = None
    """The current password; required to change one that is already set."""


PUBLIC = frozenset({"/api/auth", "/api/login", "/api/logout"})
"""API paths a browser can use before it is logged in."""


class Job:
    """One operation running in a thread; its events can be replayed from the start."""

    def __init__(self, op: AnyOperation, args: BaseModel) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.done = False
        self.finished_at = 0.0
        self._cond = threading.Condition()
        self._thread = threading.Thread(target=self._run, args=(op, args), daemon=True)
        self._thread.start()

    def _emit(self, kind: str, payload: dict[str, Any], *, final: bool = False) -> None:
        with self._cond:
            self.events.append((kind, payload))
            if final and not self.done:
                self.finished_at = time.monotonic()  # before `done`: readers check it unlocked
                self.done = True
            self._cond.notify_all()

    def _run(self, op: AnyOperation, args: BaseModel) -> None:
        def progress(
            message: str, fraction: float | None = None, data: dict[str, Any] | None = None
        ) -> None:
            self._emit("progress", {"message": message, "fraction": fraction, "data": data})

        try:
            out = op.execute(args, progress)
        except OperationError as exc:
            self._emit("error", {"detail": redact_text(str(exc))}, final=True)
        except Exception as exc:
            detail = redact_text(f"{type(exc).__name__}: {exc}")
            self._emit("error", {"detail": detail}, final=True)
        else:
            self._emit("result", out.model_dump(mode="json"), final=True)

    def wait(self, seen: int, timeout: float) -> tuple[list[tuple[str, dict[str, Any]]], bool]:
        """Events after the first `seen`, blocking until there are some (or `timeout`)."""
        with self._cond:
            if len(self.events) <= seen and not self.done:
                self._cond.wait(timeout)
            return self.events[seen:], self.done


async def _stream(job: Job) -> AsyncIterator[bytes]:
    seen = 0
    while True:
        events, done = await asyncio.to_thread(job.wait, seen, 15.0)
        if not events and not done:
            yield b": keep-alive\n\n"
            continue
        for kind, payload in events:
            yield f"event: {kind}\ndata: {json.dumps(payload)}\n\n".encode()
        seen += len(events)
        if done and seen == len(job.events):
            return


def _make_endpoint(op: AnyOperation) -> Callable[..., BaseModel]:
    def endpoint(body: Any) -> BaseModel:
        try:
            return op.execute(body, no_progress)
        except OperationError as exc:
            raise HTTPException(status_code=400, detail=redact_text(str(exc))) from exc

    # Real classes in the signature: FastAPI reads them for validation and OpenAPI.
    endpoint.__signature__ = inspect.Signature(  # type: ignore[attr-defined]
        [
            inspect.Parameter(
                "body", inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=op.input_model
            )
        ],
        return_annotation=op.output_model,
    )
    return endpoint


def _log_in(response: Response, auth: AuthStore) -> None:
    session_id = auth.new_session()
    response.set_cookie(
        COOKIE, session_id, max_age=COOKIE_MAX_AGE, httponly=True, samesite="strict"
    )


def create_app(
    registry: OperationRegistry,
    *,
    auth: AuthStore,
    allowed_hosts: set[str] | None,
    allowed_origins: set[str],
    static_dir: Path | None = STATIC_DIR,
) -> FastAPI:
    """`allowed_hosts` None accepts any Host header (the UI is served to the network; the
    login, not the address, keeps others out)."""
    # The interactive docs load scripts from a CDN on the API's own origin, and need no login.
    app = FastAPI(
        title="steptrace",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    def logged_in(request: Request) -> bool:
        bearer = request.headers.get("authorization", "")
        return _equal(bearer, f"Bearer {auth.token()}") or auth.session_valid(
            request.cookies.get(COOKIE, "")
        )

    @app.middleware("http")
    async def guard(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        host = request.headers.get("host", "")
        if allowed_hosts is not None and host not in allowed_hosts:
            return JSONResponse({"detail": "invalid host"}, status_code=400)
        origin = request.headers.get("origin")
        # Served to the network, the page's own address (whatever Host the user typed) is
        # trusted too; on this machine only the known addresses are.
        same_origin = allowed_hosts is None and origin == f"{request.url.scheme}://{host}"
        foreign = origin and origin not in allowed_origins and not same_origin
        if request.method not in SAFE_METHODS and foreign:
            return JSONResponse({"detail": "origin not allowed"}, status_code=403)
        api = request.url.path.startswith("/api/")
        given = request.query_params.get("token")
        if (
            request.method == "GET"
            and not api
            and given
            and (auth.use_login_link(given) or _equal(given, auth.token()))
        ):
            # Trade the link (or the master token) for a session cookie and drop it from the
            # address bar.
            query = str(request.url.remove_query_params("token").query)
            login = RedirectResponse(request.url.path + (f"?{query}" if query else ""), 303)
            _log_in(login, auth)
            return login
        if api and request.url.path not in PUBLIC and not logged_in(request):
            return JSONResponse({"detail": "missing or invalid token"}, status_code=401)
        return await call_next(request)

    @app.get("/api/auth", response_model=AuthStatus)
    def auth_status(request: Request) -> AuthStatus:
        known = logged_in(request)
        return AuthStatus(
            logged_in=known, password_set=auth.password_set(), user=auth.user() if known else None
        )

    @app.post("/api/login", status_code=204)
    def login(body: LoginInput, request: Request, response: Response) -> None:
        client = request.client.host if request.client else "?"
        if not auth.password_set():
            raise HTTPException(
                status_code=409, detail="No password is set; open the link `steptrace ui` printed."
            )
        if wait := auth.locked(client):
            raise HTTPException(
                status_code=429, detail=f"Too many wrong passwords; try again in {wait:.0f} s."
            )
        ok = auth.check(body.user, body.password)
        auth.record(client, ok=ok)
        if not ok:
            raise HTTPException(status_code=401, detail="Wrong user name or password.")
        _log_in(response, auth)

    @app.post("/api/logout", status_code=204)
    def logout(request: Request, response: Response) -> None:
        auth.end_session(request.cookies.get(COOKIE, ""))
        response.delete_cookie(COOKIE, samesite="strict", httponly=True)

    @app.post("/api/password", status_code=204)
    def set_password(body: PasswordInput, response: Response) -> None:
        """Sets or changes the password; every other browser is logged out."""
        stored = auth.user()
        if auth.password_set() and not (
            stored and body.current is not None and auth.check(stored, body.current)
        ):
            raise HTTPException(status_code=403, detail="The current password is wrong.")
        try:
            auth.set_password(body.user, body.password)
        except PasswordError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _log_in(response, auth)

    @app.get("/api/ops", response_model=list[OperationInfo])
    def list_operations() -> list[OperationInfo]:
        return [
            OperationInfo(
                name=op.name,
                summary=op.summary,
                input_schema=op.input_model.model_json_schema(),
                output_schema=op.output_model.model_json_schema(),
                long_running=op.long_running,
            )
            for op in registry
        ]

    jobs: dict[str, Job] = {}

    @app.post("/api/jobs/{name}", response_model=JobStarted)
    def start_job(name: str, body: dict[str, Any]) -> JobStarted:
        """Runs any operation in the background; follow it with GET /api/jobs/{id}/events."""
        try:
            op = registry.get(name)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"no operation {name!r}") from exc
        try:
            args = op.input_model.model_validate(body)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=exc.errors(include_url=False)) from exc
        now = time.monotonic()
        for old, job in list(jobs.items()):
            if job.done and now - job.finished_at >= JOB_KEEP_SECONDS:
                jobs.pop(old, None)
        job_id = secrets.token_urlsafe(12)
        jobs[job_id] = Job(op, args)
        return JobStarted(id=job_id)

    @app.get("/api/jobs/{job_id}/events")
    def job_events(job_id: str) -> StreamingResponse:
        """Server-sent events: progress…, then one result or error."""
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="no such job")
        return StreamingResponse(
            _stream(job), media_type="text/event-stream", headers={"Cache-Control": "no-store"}
        )

    for op in registry:
        app.post(
            f"/api/ops/{op.name}",
            response_model=op.output_model,
            operation_id=op.name,
            summary=op.summary,
        )(_make_endpoint(op))

    if static_dir is not None and (static_dir / "index.html").is_file():
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="ui")
    else:

        @app.get("/", include_in_schema=False)
        def ui_not_built() -> JSONResponse:
            return JSONResponse(
                {"detail": "web UI not built; `steptrace ui` builds it in a checkout"},
                status_code=503,
            )

    return app
