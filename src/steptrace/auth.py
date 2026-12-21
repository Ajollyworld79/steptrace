"""Who may use the web UI: one user per installation, kept in ~/.steptrace.

Three files, all readable by this user only:
- `ui-token`, the master token. It is created once and stays the same across launches. A
  request that carries it (`Authorization: Bearer`, or `?token=` on a page address) is
  logged in, which is how scripts and servers started in the background are reached. The
  browser never holds it: a login gives the browser a session id of its own. Replacing the
  token (a new password, or deleting the file) ends every session.
- `ui-sessions.json`, the sessions of the browsers that logged in, as hashes: a stolen copy
  of the file cannot be used as a cookie. Logging out removes a session; they survive a
  restart, so a browser stays logged in.
- `ui-auth.json`, the user name and a scrypt hash of the password they chose. There is no
  default password: only someone who already has access (a login link, the token, or a
  terminal running `steptrace password`) can set one.

`steptrace ui` opens the browser with a login link instead of the token: a random value
that works once, for two minutes, so the token does not show up in the process list.
"""

import base64
import hashlib
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

MIN_PASSWORD = 8
MAX_FAILURES = 5
LOCKOUT_SECONDS = 30.0
MAX_TRACKED_CLIENTS = 1024
GLOBAL_FREE_FAILURES = 10
"""Wrong passwords, from anyone, before every login is slowed down."""
GLOBAL_MAX_BACKOFF = 900.0
GLOBAL_FORGET_SECONDS = 3600.0
SESSION_SECONDS = 365 * 24 * 3600.0
MAX_SESSIONS = 100
LINK_SECONDS = 120.0
_SCRYPT = {"n": 2**17, "r": 8, "p": 1}
"""For new hashes. Every hash stores its own parameters, so older ones still verify."""
_SCRYPT_LOCK = threading.Lock()
"""One hash at a time: each takes ~128 MiB, which parallel guesses could multiply."""
_NO_USER_SALT = bytes(16)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, 0o600)  # also when the file already existed with looser rights


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    with _SCRYPT_LOCK:
        return hashlib.scrypt(
            password.encode(), salt=salt, n=n, r=r, p=p, maxmem=128 * r * (n + p + 2) + 2**20
        )


class PasswordError(ValueError):
    pass


@dataclass
class AuthStore:
    home: Path | None
    """Where the secrets live; None keeps them in memory (tests, the OpenAPI export)."""
    _token: str = ""
    _user: str | None = None
    _hash: dict[str, object] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _failures: dict[str, tuple[int, float]] = field(default_factory=dict)
    _global_failures: int = 0
    _global_last: float = 0.0
    _global_until: float = 0.0
    _sessions: dict[str, float] = field(default_factory=dict)
    """Session id hash -> expiry (unix time)."""
    _sessions_bound: str = ""
    """Hash of the master token `_sessions` belong to."""
    _sessions_text: str = ""
    """The sessions file as last read or written; it is re-parsed only when it differs.
    Comparing content, not mtimes: a coarse clock (Windows) can give two writes one mtime."""
    _links: dict[str, float] = field(default_factory=dict)
    """Login link hash -> expiry (monotonic); only in this process, gone after a restart."""

    @classmethod
    def in_memory(cls, token: str) -> "AuthStore":
        return cls(home=None, _token=token)

    @property
    def _token_file(self) -> Path | None:
        return self.home / "ui-token" if self.home else None

    @property
    def _auth_file(self) -> Path | None:
        return self.home / "ui-auth.json" if self.home else None

    @property
    def _sessions_file(self) -> Path | None:
        return self.home / "ui-sessions.json" if self.home else None

    def token(self) -> str:
        """The master token, created once and re-read on every call, so a token another
        process replaced (`steptrace password`) stops working at once."""
        path = self._token_file
        if path is None:
            return self._token
        try:
            self._token = path.read_text(encoding="utf-8").strip()
        except OSError:
            self._token = ""
        if len(self._token) < 32:
            self.rotate()
        return self._token

    def rotate(self) -> str:
        """A new master token: it ends every session, and the old token stops working."""
        self._token = secrets.token_urlsafe(32)
        if (path := self._token_file) is not None:
            _write_private(path, self._token)
        return self._token

    def _live_sessions(self) -> dict[str, float]:
        """The sessions of the current master token; the caller holds `_lock`. Sessions
        made under an earlier token (replaced, or its file deleted) do not count."""
        bound = _digest(self.token())
        if (path := self._sessions_file) is not None:
            try:
                text = path.read_text(encoding="utf-8")
                if text != self._sessions_text:
                    data = json.loads(text)
                    self._sessions, self._sessions_bound = data["sessions"], data["token"]
                    self._sessions_text = text
            except (OSError, ValueError, KeyError):
                self._sessions, self._sessions_bound, self._sessions_text = {}, "", ""
        if self._sessions_bound != bound:
            self._sessions, self._sessions_bound = {}, bound
        return self._sessions

    def _save_sessions(self) -> None:
        now = time.time()
        live = {k: v for k, v in self._sessions.items() if v > now}
        # Newest last: when over the limit, the sessions closest to expiring go first.
        self._sessions = dict(sorted(live.items(), key=lambda item: item[1])[-MAX_SESSIONS:])
        if (path := self._sessions_file) is not None:
            text = json.dumps({"token": self._sessions_bound, "sessions": self._sessions})
            _write_private(path, text)
            self._sessions_text = text

    def new_session(self) -> str:
        """Logs a browser in: the id it keeps in its cookie. Only a hash of it is stored."""
        session_id = secrets.token_urlsafe(32)
        with self._lock:
            self._live_sessions()[_digest(session_id)] = time.time() + SESSION_SECONDS
            self._save_sessions()
        return session_id

    def session_valid(self, session_id: str) -> bool:
        with self._lock:
            return self._live_sessions().get(_digest(session_id), 0.0) > time.time()

    def end_session(self, session_id: str) -> None:
        with self._lock:
            if self._live_sessions().pop(_digest(session_id), None) is not None:
                self._save_sessions()

    def new_login_link(self) -> str:
        """A value that logs one browser in, once, within `LINK_SECONDS` (`?token=` on a
        page address). Safe to put on a command line, unlike the master token."""
        link = secrets.token_urlsafe(32)
        with self._lock:
            now = time.monotonic()
            self._links = {k: v for k, v in self._links.items() if v > now}
            self._links[_digest(link)] = now + LINK_SECONDS
        return link

    def use_login_link(self, link: str) -> bool:
        with self._lock:
            expiry = self._links.pop(_digest(link), 0.0)
        return expiry > time.monotonic()

    def _load(self) -> None:
        path = self._auth_file
        if path is None:
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._user, self._hash = None, None
            return
        self._user, self._hash = data.get("user"), data.get("scrypt")

    def user(self) -> str | None:
        self._load()
        return self._user if self._hash else None

    def password_set(self) -> bool:
        self._load()
        return self._hash is not None

    def check(self, user: str, password: str) -> bool:
        """Whether both match. The password is hashed whatever the user name (and with no
        password set), so the time taken does not tell which part was wrong."""
        self._load()
        stored = self._stored_hash()
        # Without a usable hash, hash against a dummy one with the current parameters.
        salt, expected, (n, r, p) = stored or (
            _NO_USER_SALT,
            b"",
            (_SCRYPT["n"], _SCRYPT["r"], _SCRYPT["p"]),
        )
        digest = _scrypt(password, salt, n, r, p)
        user_ok = secrets.compare_digest(user.encode(), (self._user or "").encode())
        password_ok = secrets.compare_digest(digest, expected)
        return stored is not None and user_ok and password_ok

    def _stored_hash(self) -> tuple[bytes, bytes, tuple[int, int, int]] | None:
        """Salt, hash and the parameters the stored password was hashed with."""
        stored = self._hash
        if stored is None:
            return None
        try:
            salt = base64.b64decode(str(stored["salt"]))
            expected = base64.b64decode(str(stored["hash"]))
            return (
                salt,
                expected,
                (int(str(stored["n"])), int(str(stored["r"])), int(str(stored["p"]))),
            )
        except (KeyError, ValueError):
            return None

    def set_password(self, user: str, password: str) -> None:
        """Stores the user and a hash of the password, and ends every session."""
        user = user.strip()
        if not user:
            raise PasswordError("Choose a user name.")
        if len(password) < MIN_PASSWORD:
            raise PasswordError(f"Use at least {MIN_PASSWORD} characters.")
        salt = secrets.token_bytes(16)
        digest = _scrypt(password, salt, **_SCRYPT)
        self._user = user
        self._hash = {"salt": _b64(salt), "hash": _b64(digest), **_SCRYPT}
        if (path := self._auth_file) is not None:
            _write_private(path, json.dumps({"user": user, "scrypt": self._hash}, indent=2))
        self.rotate()

    def locked(self, client: str) -> float:
        """Seconds until `client` may try again (0: now). A client is held back after too
        many wrong passwords; everyone is, with growing delays, once wrong passwords keep
        coming whatever their address: addresses are cheap to vary, passwords are not."""
        now = time.monotonic()
        with self._lock:
            count, until = self._failures.get(client, (0, 0.0))
            own = until - now if count >= MAX_FAILURES else 0.0
            return max(0.0, own, self._global_until - now)

    def record(self, client: str, *, ok: bool) -> None:
        now = time.monotonic()
        with self._lock:
            if ok:
                self._failures.pop(client, None)
                self._global_failures, self._global_until = 0, 0.0
                return
            count, _ = self._failures.get(client, (0, 0.0))
            self._failures.pop(client, None)  # re-added last: oldest entries go first
            self._failures[client] = (count + 1, now + LOCKOUT_SECONDS)
            if len(self._failures) > MAX_TRACKED_CLIENTS:
                kept = {c: v for c, v in self._failures.items() if v[1] > now}
                self._failures = dict(list(kept.items())[-MAX_TRACKED_CLIENTS:])
            if now - self._global_last > GLOBAL_FORGET_SECONDS:
                self._global_failures = 0
            self._global_last = now
            self._global_failures += 1
            if (over := self._global_failures - GLOBAL_FREE_FAILURES) > 0:
                self._global_until = now + min(2.0 ** min(over - 1, 20), GLOBAL_MAX_BACKOFF)
