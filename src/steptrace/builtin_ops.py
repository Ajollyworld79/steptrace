"""Built-in operations, in the order the CLI and UI list them."""

import platform
from importlib.resources import files

from pydantic import BaseModel
from rich.text import Text

from steptrace import __version__
from steptrace.operations import AnyOperation, Operation, Progress, erase


class VersionInput(BaseModel):
    pass


class VersionOutput(BaseModel):
    name: str
    version: str
    python: str


def _version(_: VersionInput, progress: Progress) -> VersionOutput:
    return VersionOutput(name="steptrace", version=__version__, python=platform.python_version())


def _render_version(out: VersionOutput) -> Text:
    return Text(f"{out.name} {out.version} (Python {out.python})")


version_op = Operation(
    name="version",
    summary="Show the steptrace version.",
    input_model=VersionInput,
    output_model=VersionOutput,
    run=_version,
    render=_render_version,
)


class SkillInput(BaseModel):
    pass


class SkillOutput(BaseModel):
    text: str
    """The SKILL.md to save where the coding agent looks for skills."""


def _skill(_: SkillInput, progress: Progress) -> SkillOutput:
    return SkillOutput(text=files("steptrace").joinpath("SKILL.md").read_text(encoding="utf-8"))


skill_op = Operation(
    name="skill",
    summary="Print a skill that teaches your coding agent to use steptrace.",
    input_model=SkillInput,
    output_model=SkillOutput,
    run=_skill,
    markdown=lambda out: out.text,
)


def all_operations() -> list[AnyOperation]:
    from steptrace import bisect, demo, folders, run_ops, state_ops, test_commands

    return [
        *run_ops.OPERATIONS,
        *state_ops.OPERATIONS,
        *bisect.OPERATIONS,
        *test_commands.OPERATIONS,
        *demo.OPERATIONS,
        *folders.OPERATIONS,
        erase(skill_op),
        erase(version_op),
    ]
