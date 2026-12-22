"""Finds agent sessions on disk, resolves run ids and caches parsed runs in ~/.steptrace."""

import hashlib
import json
import os
import re
import shutil
import sys
from dataclasses import dataclass
from functools import cache
from importlib.resources import files
from pathlib import Path

from pydantic import BaseModel

from steptrace.adapters.antigravity import AntigravityAdapter
from steptrace.adapters.base import Adapter
from steptrace.adapters.claude_code import ClaudeCodeAdapter
from steptrace.adapters.codex import CodexAdapter
from steptrace.adapters.copilot import CopilotAdapter
from steptrace.adapters.copilot_cli import CopilotCliAdapter
from steptrace.adapters.gemini import GeminiAdapter
from steptrace.adapters.omp import OmpAdapter
from steptrace.adapters.pi import PiAdapter
from steptrace.model import Agent, Run, RunSummary
from steptrace.operations import OperationError

PARSER_VERSION = 2
"""Bump when adapter output changes so cached runs are re-parsed."""

ADAPTERS: dict[Agent, Adapter] = {
    "claude-code": ClaudeCodeAdapter(),
    "codex": CodexAdapter(),
    "omp": OmpAdapter(),
    "pi": PiAdapter(),
    "copilot": CopilotAdapter(),
    "copilot-cli": CopilotCliAdapter(),
    "gemini": GeminiAdapter(),
    "antigravity": AntigravityAdapter(),
}
"""Order matters where agents share a folder setting: omp is checked before Pi."""


DEMO_SESSION = "dec0de00-0000-4000-8000-000000000001"
"""The session `steptrace demo` records; `demo` resolves to it."""

FOLDERS_FILE = "folders.json"
"""Session folders added with `steptrace folders --add`, per agent."""


@dataclass(frozen=True)
class Folder:
    agent: Agent
    path: Path
    source: str
    """How steptrace knows it: "default", the environment variable that points there,
    "found" (another place the agent has used) or "added"."""


def _env_path(name: str) -> Path | None:
    value = os.environ.get(name)
    return Path(value).expanduser() if value else None


OVERRIDES: dict[Agent, str] = {
    "claude-code": "STEPTRACE_CLAUDE_PROJECTS",
    "codex": "STEPTRACE_CODEX_SESSIONS",
    "omp": "STEPTRACE_OMP_SESSIONS",
    "pi": "STEPTRACE_PI_SESSIONS",
    "copilot": "STEPTRACE_COPILOT_SESSIONS",
    "copilot-cli": "STEPTRACE_COPILOT_CLI_SESSIONS",
    "gemini": "STEPTRACE_GEMINI_SESSIONS",
    "antigravity": "STEPTRACE_ANTIGRAVITY_SESSIONS",
}
"""Replace the folders steptrace finds for an agent (tests point these at empty folders)."""


def _pi_family_owner() -> Agent:
    """Who PI_CODING_AGENT_DIR belongs to: omp is a fork of Pi and reads the same variables.
    The one installed gets it; with both or neither, omp (Pi's folder can be added)."""
    omp, pi = shutil.which("omp") is not None, shutil.which("pi") is not None
    return "pi" if pi and not omp else "omp"


def _vscode_user_dirs(home: Path) -> list[tuple[Path, str]]:
    """VS Code's User folder: portable mode, then the stable and Insiders builds."""
    found: list[tuple[Path, str]] = []
    if (portable := _env_path("VSCODE_PORTABLE")) is not None:
        found.append((portable / "user-data" / "User", "VSCODE_PORTABLE"))
    if sys.platform == "darwin":
        config = home / "Library" / "Application Support"
    elif sys.platform == "win32":
        config = _env_path("APPDATA") or home / "AppData" / "Roaming"
    else:
        config = _env_path("XDG_CONFIG_HOME") or home / ".config"
    found.append((config / "Code" / "User", "default"))
    found.append((config / "Code - Insiders" / "User", "found"))
    return found


def _detected(agent: Agent) -> list[Folder]:
    """The folder the agent writes to, honouring the agent's own setting for moving it.

    The first folder is listed even when missing, so `steptrace folders` shows where steptrace
    looked. The rest only when they exist: logs from before a move, or from older versions.
    """
    home = Path.home()
    override = OVERRIDES[agent]
    if (path := _env_path(override)) is not None:
        return [Folder(agent, path, override)]
    candidates: list[tuple[Path, str]] = []
    if agent == "claude-code":
        if (path := _env_path("CLAUDE_CONFIG_DIR")) is not None:
            candidates.append((path / "projects", "CLAUDE_CONFIG_DIR"))
        candidates.append((home / ".claude" / "projects", "default"))
        # Some Claude Code versions write to the XDG config folder instead.
        xdg = _env_path("XDG_CONFIG_HOME") or home / ".config"
        candidates.append((xdg / "claude" / "projects", "found"))
    elif agent == "codex":
        codex_home = _env_path("CODEX_HOME")
        base = codex_home or home / ".codex"
        candidates.append((base / "sessions", "CODEX_HOME" if codex_home else "default"))
        candidates.append((base / "archived_sessions", "found"))  # Codex's archive
        if codex_home is not None:
            candidates.append((home / ".codex" / "sessions", "default"))
    elif agent in ("omp", "pi"):
        if _pi_family_owner() == agent:
            if (path := _env_path("PI_CODING_AGENT_SESSION_DIR")) is not None:
                candidates.append((path, "PI_CODING_AGENT_SESSION_DIR"))
            if (path := _env_path("PI_CODING_AGENT_DIR")) is not None:
                candidates.append((path / "sessions", "PI_CODING_AGENT_DIR"))
        if agent == "omp" and (config_dir := os.environ.get("PI_CONFIG_DIR")):
            candidates.append((home / config_dir / "agent" / "sessions", "PI_CONFIG_DIR"))
        name = ".omp" if agent == "omp" else ".pi"
        candidates.append((home / name / "agent" / "sessions", "default"))
    elif agent == "copilot":
        for user, source in _vscode_user_dirs(home):
            candidates.append((user / "workspaceStorage", source))
            # Chats opened without a folder.
            candidates.append((user / "globalStorage" / "emptyWindowChatSessions", "found"))
    elif agent == "copilot-cli":
        copilot_home = _env_path("COPILOT_HOME")
        base = copilot_home or home / ".copilot"
        candidates.append((base / "session-state", "COPILOT_HOME" if copilot_home else "default"))
        if copilot_home is not None:
            candidates.append((home / ".copilot" / "session-state", "default"))
    elif agent == "antigravity":
        gemini = home / ".gemini"
        candidates.append((gemini / "antigravity-cli" / "brain", "default"))
        candidates.append((gemini / "antigravity" / "brain", "found"))  # the app
        candidates.append((gemini / "antigravity-ide" / "brain", "found"))
    else:
        gemini_home = _env_path("GEMINI_CLI_HOME")
        base = gemini_home or home
        candidates.append(
            (base / ".gemini" / "tmp", "GEMINI_CLI_HOME" if gemini_home else "default")
        )
        if gemini_home is not None:
            candidates.append((home / ".gemini" / "tmp", "default"))
    first, *rest = candidates
    return [Folder(agent, *first), *(Folder(agent, p, s) for p, s in rest if p.is_dir())]


def added_folders(home: Path) -> dict[Agent, list[str]]:
    try:
        data = json.loads((home / FOLDERS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        agent: [p for p in data.get(agent, []) if isinstance(p, str)]
        for agent in ADAPTERS
        if isinstance(data.get(agent), list)
    }


def save_added_folders(home: Path, folders: dict[Agent, list[str]]) -> None:
    private_home(home)
    tmp = home / f"{FOLDERS_FILE}.tmp"
    tmp.write_text(json.dumps(folders, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(home / FOLDERS_FILE)


def private_home(home: Path) -> None:
    """Creates the home folder readable by its owner only: it holds copies of session
    content. Files inside are private through the umask the CLI sets."""
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(home, 0o700)


def safe_name(value: str) -> str:
    """`value` as one file-name part: unchanged if it is plain, otherwise a hash, so an id
    from a log cannot add path separators or `..`."""
    if re.fullmatch(r"[A-Za-z0-9._-]+", value) and not value.startswith("."):
        return value
    return hashlib.sha256(value.encode()).hexdigest()[:24]


def inside(root: Path, target: Path) -> bool:
    """Whether `target` stays within `root` once symlinks are followed."""
    return Path(os.path.realpath(target)).is_relative_to(os.path.realpath(root))


def same_folder(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


@dataclass(frozen=True)
class Settings:
    home: Path
    folders: tuple[Folder, ...]
    """Where agent logs are read from: detected folders, then the ones the user added."""

    @property
    def roots(self) -> dict[Agent, tuple[Path, ...]]:
        """Each agent's folders, plus steptrace's demo folder for Claude Code."""
        roots = {
            agent: tuple(f.path for f in self.folders if f.agent == agent) for agent in ADAPTERS
        }
        roots["claude-code"] += (self.home / "demo" / "claude-code",)
        return roots

    @classmethod
    def from_env(cls) -> "Settings":
        home = _env_path("STEPTRACE_HOME") or Path.home() / ".steptrace"
        private_home(home)
        folders: list[Folder] = []
        added = added_folders(home)
        for agent in ADAPTERS:
            found = [
                *_detected(agent),
                *(Folder(agent, Path(p), "added") for p in added.get(agent, [])),
            ]
            for folder in found:
                if not any(same_folder(folder.path, f.path) for f in folders):
                    folders.append(folder)
        return cls(home=home, folders=tuple(folders))


def _sort_key(run: RunSummary) -> float:
    moment = run.ended_at or run.started_at
    return moment.timestamp() if moment else 0.0


SHORT_ID_MIN = 8


def _common_prefix(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        n += 1
    return n


def _assign_short_ids(runs: list[RunSummary]) -> None:
    # Codex ids are UUIDv7 (time-ordered), so sessions from the same hour share long prefixes.
    ids = sorted({r.session_id for r in runs})
    short: dict[str, str] = {}
    for i, sid in enumerate(ids):
        before = _common_prefix(sid, ids[i - 1]) if i > 0 else 0
        after = _common_prefix(sid, ids[i + 1]) if i + 1 < len(ids) else 0
        short[sid] = sid[: max(SHORT_ID_MIN, before + 1, after + 1)]
    for run in runs:
        run.short_id = short[run.session_id]


def _inherit_parent_titles(runs: list[RunSummary]) -> None:
    """Child threads open with a generated prompt (e.g. a guardian review template), so
    they show their parent's title; `thread_source` tells them apart."""
    titles = {r.session_id: r.title for r in runs if r.parent_session_id is None}
    for run in runs:
        if run.parent_session_id and (parent_title := titles.get(run.parent_session_id)):
            run.title = parent_title


def _dedupe(runs: list[RunSummary]) -> list[RunSummary]:
    """One run per id. omp copies subagent logs into a continued session's directory; the
    copy that saw the most is kept."""
    best: dict[str, RunSummary] = {}
    for run in runs:
        kept = best.get(run.id)
        if kept is None or (_sort_key(run), run.size_bytes) > (_sort_key(kept), kept.size_bytes):
            best[run.id] = run
    return list(best.values())


def list_runs(settings: Settings, agent: Agent | None = None) -> list[RunSummary]:
    """All sessions, newest first. Unreadable files are skipped, never fatal.

    Short ids are unique across every agent, even when the result is filtered by `agent`,
    so any id `ls` prints resolves to exactly one session.
    """
    runs: list[RunSummary] = []
    for name, adapter in ADAPTERS.items():
        for root in settings.roots[name]:
            if not root.is_dir():
                continue
            for path in adapter.discover(root):
                try:
                    summary = adapter.summarize(path)
                except OSError:
                    continue
                if summary is not None:
                    runs.append(summary)
    runs = _dedupe(runs)
    _assign_short_ids(runs)
    _inherit_parent_titles(runs)
    runs.sort(key=_sort_key, reverse=True)
    return [r for r in runs if agent is None or r.agent == agent]


def resolve(settings: Settings, ref: str) -> RunSummary:
    """`latest`, `demo`, a full id (`codex:<uuid>`) or a unique prefix of the session id."""
    runs = list_runs(settings)
    if ref == "demo":
        ref = DEMO_SESSION
        if not any(r.session_id == DEMO_SESSION for r in runs):
            raise OperationError("No demo session yet. Run `steptrace demo` first.")
    if not runs:
        raise OperationError(
            "No agent sessions found (see `steptrace folders` for where steptrace looks). Try"
            " `steptrace demo` for a sample session."
        )
    if ref == "latest":
        return runs[0]
    agent, _, rest = ref.partition(":")
    needle, agent_filter = (rest, agent) if rest and agent in ADAPTERS else (ref, None)
    matches = [
        r
        for r in runs
        if r.session_id.startswith(needle) and (agent_filter is None or r.agent == agent_filter)
    ]
    if not matches:
        raise OperationError(f"No session matches {ref!r}. Run `steptrace ls` to see sessions.")
    if len(matches) > 1:
        ids = ", ".join(r.id for r in matches[:5])
        raise OperationError(
            f"{ref!r} matches {len(matches)} sessions ({ids}); use a longer prefix."
        )
    return matches[0]


@cache
def _spec_digest() -> str:
    specs = files("steptrace.adapters.specs")
    digest = hashlib.sha256()
    for name in sorted(p.name for p in specs.iterdir() if p.name.endswith(".toml")):
        digest.update(specs.joinpath(name).read_bytes())
    return digest.hexdigest()[:16]


def _cache_path(settings: Settings, source: Path) -> Path:
    key = hashlib.sha256(str(source).encode()).hexdigest()[:24]
    return settings.home / "cache" / "runs" / f"{key}.json"


def cache_stamp(source: Path) -> str:
    """Changes whenever the log, the parser or an adapter spec changes."""
    stat = source.stat()
    return f"{stat.st_size}:{stat.st_mtime_ns}:{PARSER_VERSION}:{_spec_digest()}"


def load_run(settings: Settings, summary: RunSummary) -> Run:
    """Parses a session, reusing ~/.steptrace's cache while the log and specs are unchanged."""
    source = Path(summary.source_path)
    cache_file = _cache_path(settings, source)
    stamp = cache_stamp(source)
    try:
        cached = CachedRun.model_validate_json(cache_file.read_bytes())
    except (OSError, ValueError):
        cached = None
    if cached is not None and cached.stamp == stamp:
        return cached.run
    run = ADAPTERS[summary.agent].parse(source)
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache_file.with_suffix(".tmp")
    tmp.write_text(CachedRun(stamp=stamp, run=run).model_dump_json(), encoding="utf-8")
    tmp.replace(cache_file)
    return run


class CachedRun(BaseModel):
    stamp: str
    run: Run
