"""skill: teaches a coding agent to use steptrace, by a SKILL.md in its skills folder."""

import hashlib
import json
import os
from importlib.resources import files
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from steptrace.operations import AnyOperation, Operation, OperationError, Progress, erase
from steptrace.redact import shown_path
from steptrace.store import Settings

type SkillTarget = Literal["claude-code", "other-agents"]
type SkillStatus = Literal["missing", "current", "old", "edited"]

READERS: dict[SkillTarget, str] = {
    "claude-code": "Claude Code",
    "other-agents": "Codex, GitHub Copilot, Antigravity, Gemini CLI, omp and Pi",
}
"""Two folders reach every agent: Claude Code reads only its own, the rest a shared one."""
RECORD = "skills.json"
"""sha256 of the skill steptrace last saved, per file: tells an older version, which may be
replaced, from one the user changed."""


class SkillInput(BaseModel):
    save_for: SkillTarget | None = Field(
        default=None, description="Save the skill where these agents look for it."
    )
    replace: bool = Field(
        default=False, description="With --save-for: overwrite a skill file you have changed."
    )
    check: bool = Field(
        default=False, description="Show where the skill is saved and if it is up to date."
    )


class SkillPlace(BaseModel):
    target: SkillTarget
    agents: str
    path: str
    status: SkillStatus
    """old: saved by an earlier steptrace. edited: not as steptrace saved it."""


class SkillOutput(BaseModel):
    text: str
    """The SKILL.md of this version."""
    places: list[SkillPlace]
    message: str | None = None
    """What the command did or found; without one, the text is the answer."""


def _text() -> str:
    return files("steptrace").joinpath("SKILL.md").read_text(encoding="utf-8")


def _path(target: SkillTarget) -> Path:
    if target == "claude-code":
        config = os.environ.get("CLAUDE_CONFIG_DIR")
        base = Path(config).expanduser() if config else Path.home() / ".claude"
    else:
        base = Path.home() / ".agents"
    return base / "skills" / "steptrace" / "SKILL.md"


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _record(home: Path) -> dict[str, str]:
    try:
        data = json.loads((home / RECORD).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _status(path: Path, text: str, home: Path) -> SkillStatus:
    try:
        saved = path.read_bytes()
    except OSError:
        return "missing"
    if saved == text.encode():
        return "current"
    return "old" if _record(home).get(str(path)) == _digest(saved) else "edited"


def _places(text: str, home: Path) -> list[SkillPlace]:
    return [
        SkillPlace(
            target=target,
            agents=agents,
            path=str(_path(target)),
            status=_status(_path(target), text, home),
        )
        for target, agents in READERS.items()
    ]


def _save(target: SkillTarget, text: str, home: Path, *, replace: bool) -> str:
    path = _path(target)
    status = _status(path, text, home)
    shown = shown_path(str(path))
    if status == "edited" and not replace:
        raise OperationError(
            f"{shown} is not as steptrace saved it, so it may hold your own changes."
            " Use --replace to overwrite it."
        )
    if status != "current":
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode())
        except OSError as exc:
            raise OperationError(f"Could not write {shown}: {exc.strerror}") from exc
    record = {**_record(home), str(path): _digest(text.encode())}
    (home / RECORD).write_text(json.dumps(record, indent=1), encoding="utf-8")
    did = {
        "missing": "Saved",
        "current": "Already up to date:",
        "old": "Updated",
        "edited": "Replaced",
    }
    return f"{did[status]} {shown}, read by {READERS[target]}."


STATUS_TEXT: dict[SkillStatus, str] = {
    "missing": "not saved",
    "current": "up to date",
    "old": "an older version; save again to update",
    "edited": "changed since steptrace saved it",
}


def _skill(args: SkillInput, progress: Progress) -> SkillOutput:
    text = _text()
    home = Settings.from_env().home
    message = None
    if args.save_for:
        message = _save(args.save_for, text, home, replace=args.replace)
    places = _places(text, home)
    if args.check and not message:
        message = "\n".join(
            f"{p.target}: {STATUS_TEXT[p.status]} ({shown_path(p.path)}, read by {p.agents})"
            for p in places
        )
    return SkillOutput(text=text, places=places, message=message)


OPERATIONS: list[AnyOperation] = [
    erase(
        Operation(
            name="skill",
            summary="A skill that teaches your coding agent to use steptrace on its own.",
            input_model=SkillInput,
            output_model=SkillOutput,
            run=_skill,
            markdown=lambda out: f"{out.message}\n" if out.message else out.text,
        )
    )
]
