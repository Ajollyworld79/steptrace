"""skill: saved where agents look, and never over the user's own changes."""

import re
import shlex
from pathlib import Path

import pytest
from typer.main import get_command

from steptrace import skill
from steptrace.cli import build_cli
from steptrace.operations import OperationError, default_registry, no_progress
from steptrace.skill import SkillInput, SkillOutput, SkillTarget, _skill


@pytest.fixture
def home(env: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(env))
    monkeypatch.setenv("USERPROFILE", str(env))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    return env


def run(save_for: SkillTarget | None = None, *, replace: bool = False) -> SkillOutput:
    return _skill(SkillInput(save_for=save_for, replace=replace), no_progress)


def status(out: SkillOutput) -> dict[str, str]:
    return {p.target: p.status for p in out.places}


def test_saves_where_each_agent_looks(home: Path) -> None:
    assert status(run()) == {"claude-code": "missing", "other-agents": "missing"}
    run("claude-code")
    out = run("other-agents")
    assert status(out) == {"claude-code": "current", "other-agents": "current"}
    for folder in (".claude", ".agents"):
        saved = home / folder / "skills" / "steptrace" / "SKILL.md"
        assert saved.read_text(encoding="utf-8") == out.text


def test_an_older_version_is_updated_but_a_changed_file_is_kept(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = home / ".agents" / "skills" / "steptrace" / "SKILL.md"
    with monkeypatch.context() as earlier:
        earlier.setattr(skill, "_text", lambda: "an older skill\n")
        run("other-agents")
    assert status(run())["other-agents"] == "old"
    assert status(run("other-agents"))["other-agents"] == "current"

    path.write_text("my own version\n", encoding="utf-8")
    assert status(run())["other-agents"] == "edited"
    with pytest.raises(OperationError, match="--replace"):
        run("other-agents")
    assert path.read_text(encoding="utf-8") == "my own version\n"
    assert status(run("other-agents", replace=True))["other-agents"] == "current"


def test_every_command_in_the_skill_exists() -> None:
    commands = get_command(build_cli(default_registry())).commands  # type: ignore[attr-defined]
    used = re.findall(
        r"steptrace ((?:bisect|checkout|history|ls|show|step|tests|verify|why)\b[^`\n#]*)",
        skill._text(),
    )
    assert {line.split()[0] for line in used} == {
        "bisect", "checkout", "history", "ls", "show", "step", "tests", "verify", "why",
    }  # fmt: skip
    for line in used:
        name, *words = shlex.split(line.replace("<", "").replace(">", ""))
        options = {o for p in commands[name].params for o in p.opts}
        assert {w for w in words if w.startswith("--")} <= options, line
    why_options = {o for p in commands["why"].params for o in p.opts}
    listed = set(re.findall(r"^- `(--[a-z]+)", skill._text(), re.MULTILINE)) - {"--json"}
    assert listed <= why_options
