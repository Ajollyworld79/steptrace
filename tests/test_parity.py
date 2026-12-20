"""Every operation must be reachable from the CLI, the API and (via the schema) the UI."""

from typer.main import get_command

from steptrace import openapi_export
from steptrace.api import create_app
from steptrace.auth import AuthStore
from steptrace.cli import build_cli
from steptrace.operations import default_registry

CLI_ONLY = {"ui", "password"}  # launch and secure the UI itself


def test_cli_and_api_expose_exactly_the_registered_operations() -> None:
    registry = default_registry()
    ops = set(registry.names())

    cli = get_command(build_cli(registry))
    cli_commands = set(cli.commands) - CLI_ONLY  # type: ignore[attr-defined]

    app = create_app(
        registry, auth=AuthStore.in_memory("t"), allowed_hosts=set(), allowed_origins=set()
    )
    api_ops = {
        path.removeprefix("/api/ops/")
        for path in app.openapi()["paths"]
        if path.startswith("/api/ops/")
    }

    assert cli_commands == ops
    assert api_ops == ops


def test_ui_schema_is_up_to_date() -> None:
    """The UI is typed against web/src/api/openapi.json; regenerate it when models change."""
    assert openapi_export.TARGET.read_text() == openapi_export.render(), (
        "web/src/api/openapi.json is stale: run `uv run python -m steptrace.openapi_export`"
        " and `npm run gen:api` in web/"
    )
