"""Typer CLI generated from the operations registry, plus the `ui` launcher."""

import getpass
import inspect
import os
from typing import Annotated, Any

import typer
from pydantic import BaseModel, ValidationError
from pydantic_core import PydanticUndefined
from rich.console import Console
from rich.table import Table

from steptrace.operations import (
    POSITIONAL,
    AnyOperation,
    OperationError,
    OperationRegistry,
    default_registry,
)

console = Console()
err_console = Console(stderr=True)

_JSON_PARAM = "json_output"
_MARKDOWN_PARAM = "markdown_output"


def _render_fields(out: BaseModel) -> Table:
    table = Table(show_header=False, box=None)
    for key, value in out.model_dump().items():
        table.add_row(f"[bold]{key}[/bold]", str(value))
    return table


def _make_command(op: AnyOperation) -> Any:
    params: list[inspect.Parameter] = []
    for field_name, field in op.input_model.model_fields.items():
        if field_name in (_JSON_PARAM, _MARKDOWN_PARAM):
            raise ValueError(f"{op.name}: input field {field_name!r} is reserved")
        flag = "--" + field_name.replace("_", "-")
        required = field.default is PydanticUndefined and field.default_factory is None
        default: Any = ... if required else field.get_default(call_default_factory=True)
        extra = field.json_schema_extra if isinstance(field.json_schema_extra, dict) else {}
        param: Any = (
            typer.Argument(help=field.description, show_default=True)
            if extra.get(POSITIONAL)
            else typer.Option(flag, help=field.description)
        )
        params.append(
            inspect.Parameter(
                field_name,
                inspect.Parameter.KEYWORD_ONLY,
                annotation=Annotated[field.annotation, param],
                default=default,
            )
        )
    params.append(
        inspect.Parameter(
            _JSON_PARAM,
            inspect.Parameter.KEYWORD_ONLY,
            annotation=Annotated[bool, typer.Option("--json", help="Print the result as JSON.")],
            default=False,
        )
    )
    if op.markdown and op.render:
        option = typer.Option("--markdown", help="Print a Markdown report, to share or to pipe.")
        params.append(
            inspect.Parameter(
                _MARKDOWN_PARAM,
                inspect.Parameter.KEYWORD_ONLY,
                annotation=Annotated[bool, option],
                default=False,
            )
        )

    def command(**kwargs: Any) -> None:
        as_json = kwargs.pop(_JSON_PARAM)
        as_markdown = kwargs.pop(_MARKDOWN_PARAM, op.render is None)
        try:
            args = op.input_model(**kwargs)
        except ValidationError as exc:
            err_console.print(f"[red]Invalid input:[/red] {exc}")
            raise typer.Exit(2) from exc

        def show(
            message: str, fraction: float | None = None, data: dict[str, Any] | None = None
        ) -> None:
            # For someone watching. In a pipe or an agent's shell it would bury the result.
            if err_console.is_terminal:
                err_console.log(message)

        try:
            out = op.execute(args, show)
        except OperationError as exc:
            err_console.print(f"[red]Error:[/red] {exc}")
            raise typer.Exit(1) from exc
        if as_json:
            console.print_json(out.model_dump_json())
        elif as_markdown and op.markdown:
            typer.echo(op.markdown(out), nl=False)
        else:
            console.print(op.render(out) if op.render else _render_fields(out))

    command.__signature__ = inspect.Signature(params)  # type: ignore[attr-defined]
    command.__doc__ = op.summary
    return command


def build_cli(registry: OperationRegistry) -> typer.Typer:
    app = typer.Typer(
        no_args_is_help=True,
        add_completion=False,
        help=(
            "steptrace: find the step that broke it. "
            "Bisect, verify and rebuild coding agent sessions."
        ),
    )
    for op in registry:
        app.command(name=op.name, help=op.summary)(_make_command(op))

    @app.command(name="ui")
    def ui(
        port: Annotated[
            int | None,
            typer.Option(help="Port (default 8770, or a free one if taken; 0: a free one)."),
        ] = None,
        host: Annotated[
            str,
            typer.Option(help="Address to serve on; beyond 127.0.0.1 a password is required."),
        ] = "127.0.0.1",
        browser: Annotated[bool, typer.Option(help="Open the browser.")] = True,
        allow_origin: Annotated[
            list[str] | None,
            typer.Option(help="Extra allowed Origin, e.g. the Vite dev server."),
        ] = None,
    ) -> None:
        """Start the web UI (everything the CLI can do)."""
        from steptrace.server import serve

        try:
            serve(
                registry,
                host=host,
                port=port,
                open_browser=browser,
                extra_origins=allow_origin or [],
            )
        except OperationError as exc:
            err_console.print(f"[red]Error:[/red] {exc}")
            raise typer.Exit(1) from exc

    @app.command(name="password")
    def password(
        user: Annotated[
            str | None, typer.Option(help="User name to log in with (default: the current one).")
        ] = None,
    ) -> None:
        """Set or change the web UI's login. Every browser is logged out."""
        from steptrace.auth import AuthStore, PasswordError
        from steptrace.store import Settings

        auth = AuthStore(Settings.from_env().home)
        name = user or auth.user() or getpass.getuser()
        secret = typer.prompt("New password", hide_input=True, confirmation_prompt=True)
        try:
            auth.set_password(name, secret)
        except PasswordError as exc:
            err_console.print(f"[red]Error:[/red] {exc}")
            raise typer.Exit(1) from exc
        console.print(f"Password set for [bold]{name}[/bold]. Every browser has to log in again.")

    return app


def main() -> None:
    # Caches, blobs, clones and logs hold session content: create them private to the user.
    os.umask(0o077)
    build_cli(default_registry())()
