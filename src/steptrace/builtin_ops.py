"""Built-in operations, in the order the CLI and UI list them."""

import platform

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


def all_operations() -> list[AnyOperation]:
    from steptrace import (
        bisect,
        demo,
        folders,
        history,
        run_ops,
        skill,
        state_ops,
        test_commands,
        why,
    )

    return [
        *run_ops.OPERATIONS,
        *state_ops.OPERATIONS,
        *why.OPERATIONS,
        *bisect.OPERATIONS,
        *history.OPERATIONS,
        *test_commands.OPERATIONS,
        *demo.OPERATIONS,
        *folders.OPERATIONS,
        *skill.OPERATIONS,
        erase(version_op),
    ]
