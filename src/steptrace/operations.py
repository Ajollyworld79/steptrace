"""The operations registry: every user-facing capability is defined exactly once here.

The CLI and the HTTP API are generated from the registry, and the web UI renders whatever
the API lists, so a capability cannot exist in one surface and be missing from another.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import BaseModel
from rich.console import RenderableType

from steptrace.redact import redact_model


class Progress(Protocol):
    """Receives progress updates from long-running operations.

    `data` carries structured state for UIs (e.g. which step a bisect just tested); the
    CLI shows only the message.
    """

    def __call__(
        self, message: str, fraction: float | None = None, data: dict[str, Any] | None = None
    ) -> None: ...


def no_progress(
    message: str, fraction: float | None = None, data: dict[str, Any] | None = None
) -> None:
    """Progress sink that discards updates."""


POSITIONAL = "cli_positional"
"""Set `json_schema_extra={POSITIONAL: True}` on a field to make it a CLI argument."""

CHOICES = "ui_choices"
"""Set `json_schema_extra={CHOICES: ...}` to let the UI offer a picker instead of free text:
"runs" lists sessions (from `ls`); "tests" suggests commands (from `tests`, for the form's
`run`); "folders" lists the folders sessions ran in. The CLI ignores it."""


class OperationError(Exception):
    """An expected failure the user can act on, reported without a traceback."""


@dataclass(frozen=True, slots=True)
class Operation[I: BaseModel, O: BaseModel]:
    name: str
    summary: str
    input_model: type[I]
    output_model: type[O]
    run: Callable[[I, Progress], O]
    render: Callable[[O], RenderableType] | None = None
    """Optional terminal rendering; without it the CLI prints the output fields."""
    markdown: Callable[[O], str] | None = None
    """The result as Markdown to share: the CLI prints it with `--markdown`, or always when
    there is no `render`."""
    long_running: bool = False
    """The web UI runs it as a job and streams its progress."""

    def execute(self, args: I, progress: Progress) -> O:
        """Runs the operation for a user: what every surface shows has secrets masked."""
        return redact_model(self.run(args, progress))


type AnyOperation = Operation[BaseModel, BaseModel]


def erase[I: BaseModel, O: BaseModel](op: Operation[I, O]) -> AnyOperation:
    """Forgets an operation's concrete models so different operations share one list."""
    return op  # type: ignore[return-value]


class OperationRegistry:
    def __init__(self) -> None:
        self._ops: dict[str, AnyOperation] = {}

    def add[I: BaseModel, O: BaseModel](self, op: Operation[I, O]) -> None:
        if op.name in self._ops:
            raise ValueError(f"operation {op.name!r} is already registered")
        if not op.name.replace("-", "").isalnum() or op.name != op.name.lower():
            raise ValueError(f"operation name {op.name!r} must be lowercase kebab-case")
        self._ops[op.name] = op  # type: ignore[assignment]

    def get(self, name: str) -> AnyOperation:
        return self._ops[name]

    def names(self) -> list[str]:
        return list(self._ops)

    def __iter__(self) -> Iterator[AnyOperation]:
        return iter(self._ops.values())


def default_registry() -> OperationRegistry:
    from steptrace import builtin_ops

    registry = OperationRegistry()
    for op in builtin_ops.all_operations():
        registry.add(op)
    return registry
