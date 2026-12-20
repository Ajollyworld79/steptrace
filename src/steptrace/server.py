"""Runs the local web UI, behind a login kept in ~/.steptrace (see `auth`).

The UI can run shell commands (bisect runs your test command), so it never answers a
browser that has not logged in: through the single-use link printed here, or with the
password the user chose. Served beyond this machine (`--host`), it requires that password.
"""

import os
import shutil
import socket
import subprocess
import webbrowser
from pathlib import Path

import uvicorn
from rich.console import Console
from rich.markup import escape
from rich.style import Style
from rich.text import Text

from steptrace.api import STATIC_DIR, create_app
from steptrace.auth import AuthStore
from steptrace.operations import OperationError, OperationRegistry
from steptrace.redact import shown_path
from steptrace.store import Settings

LOOPBACK = "127.0.0.1"
DEFAULT_PORT = 8770


def _family(host: str) -> socket.AddressFamily:
    return socket.AF_INET6 if ":" in host else socket.AF_INET


def _free_port(host: str) -> int:
    with socket.socket(_family(host)) as sock:
        sock.bind((host, 0))
        port: int = sock.getsockname()[1]
        return port


def _available(host: str, port: int) -> bool:
    """Whether the server can listen on `port`. Binds as the server does: on macOS and
    Linux with SO_REUSEADDR, so connections a browser still holds to a stopped server do
    not count, while a running server does. (On Windows the option would allow taking a
    port another program listens on, and asyncio does not set it there either.)"""
    with socket.socket(_family(host)) as sock:
        if os.name == "posix":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError:
            return False
        return True


def _local_hosts(host: str, port: int) -> set[str]:
    """The Host headers a browser on this machine sends; IPv6 literals come in brackets."""
    hosts = {f"{LOOPBACK}:{port}", f"localhost:{port}"}
    if host == "::1":
        hosts.add(f"[::1]:{port}")
    return hosts


SOURCE_WEB = Path(__file__).resolve().parents[2] / "web"
"""The UI's sources in a checkout of the repository (absent in an installed package)."""


def _ensure_ui(console: Console) -> None:
    """Builds the web UI on the first `steptrace ui` from a checkout; the built files are
    not in git. An installed package ships them."""
    if (STATIC_DIR / "index.html").is_file():
        return
    if not (SOURCE_WEB / "package.json").is_file():
        raise OperationError(f"The web UI is missing from this installation ({STATIC_DIR}).")
    npm = shutil.which("npm")
    if npm is None:
        raise OperationError(
            "The web UI is built from source on first use, which needs Node.js 24 or newer"
            " (https://nodejs.org). Install it and run `steptrace ui` again. Every command"
            " also works in the terminal without it."
        )
    console.print("Building the web UI (first run from a checkout, about a minute)…")
    steps = [] if (SOURCE_WEB / "node_modules").is_dir() else [[npm, "ci", "--no-audit"]]
    for args in [*steps, [npm, "run", "build"]]:
        # Fixed arguments, run in the repository's own web/ folder.
        proc = subprocess.run(args, cwd=SOURCE_WEB, capture_output=True, text=True, check=False)  # noqa: S603
        if proc.returncode != 0:
            tail = (proc.stdout + proc.stderr).strip().splitlines()[-15:]
            raise OperationError(
                f"Building the web UI failed (`{' '.join(args[1:])}` in {SOURCE_WEB}):\n"
                + "\n".join(tail)
            )


def serve(
    registry: OperationRegistry,
    *,
    host: str = LOOPBACK,
    port: int | None = None,
    open_browser: bool = True,
    extra_origins: list[str] | None = None,
) -> None:
    """`port` None: the default port, or a free one if it is taken; 0: always a free one."""
    console = Console(stderr=True)
    home = Settings.from_env().home
    auth = AuthStore(home)
    local = host in (LOOPBACK, "localhost", "::1")
    if not local and not auth.password_set():
        raise OperationError(
            "Serving the UI beyond this machine needs a password: run `steptrace password` first."
        )
    _ensure_ui(console)
    if port is None:
        port = DEFAULT_PORT if _available(host, DEFAULT_PORT) else _free_port(host)
        if port != DEFAULT_PORT:
            console.print(f"[yellow]Port {DEFAULT_PORT} is in use; using {port}.[/yellow]")
    elif port == 0:
        port = _free_port(host)
    shown = LOOPBACK if host in ("0.0.0.0", "::") else host  # noqa: S104 - a display address
    netloc = f"[{shown}]:{port}" if ":" in shown else f"{shown}:{port}"
    base = f"http://{netloc}"
    app = create_app(
        registry,
        auth=auth,
        allowed_hosts=_local_hosts(host, port) if local else None,
        allowed_origins={base, f"http://localhost:{port}", *(extra_origins or [])},
    )
    # The link opened in the browser works once: it ends up in the process list, where the
    # master token must not be. Without a browser (a server left running in the background)
    # the printed link carries the master token, which keeps working.
    url = f"{base}/?token={auth.new_login_link() if open_browser else auth.token()}"
    # Not markup: an IPv6 address has brackets of its own.
    line = Text.assemble("steptrace UI: ", (url, Style(link=url)), "  (Ctrl+C to stop)")
    console.print(line, soft_wrap=True)  # never folded, so the link can be copied whole
    if open_browser:
        console.print(
            "[dim]This link works once, for two minutes. For another browser, run"
            " `steptrace ui` again, or open the address with `?token=` and the contents of"
            f" {escape(shown_path(str(home / 'ui-token')))}.[/dim]"
        )
    if auth.password_set():
        console.print(
            f"[dim]Or open {escape(base)} and log in as {escape(auth.user() or '')}.[/dim]"
        )
    else:
        console.print(
            f"[dim]After opening it once, {escape(base)} works in that browser on its own."
            " To log in with a password instead, set one with `steptrace password`.[/dim]"
        )
    if not local:
        console.print(
            "[yellow]Served to the network over plain HTTP: passwords and pages travel"
            " unencrypted. Prefer an SSH tunnel or a proxy with TLS.[/yellow]"
        )
    if open_browser:
        webbrowser.open(url)
    # No proxy headers: the lockout is keyed on the peer's address, and uvicorn would take
    # it from a spoofable `X-Forwarded-For` for connections from this machine.
    uvicorn.run(app, host=host, port=port, log_level="warning", proxy_headers=False)
