import json
import platform

import click
from typer.testing import CliRunner, Result

from steptrace import __version__
from steptrace.cli import build_cli
from steptrace.operations import OperationRegistry, default_registry

runner = CliRunner()


def plain(result: Result) -> str:
    """Output without ANSI styling; Rich forces a terminal on CI (GITHUB_ACTIONS)."""
    return click.unstyle(result.output)


def test_version_command_prints_package_and_python_version() -> None:
    result = runner.invoke(build_cli(default_registry()), ["version"])
    assert result.exit_code == 0
    assert f"steptrace {__version__}" in plain(result)
    assert platform.python_version() in plain(result)


def test_skill_prints_a_file_agents_can_load() -> None:
    result = CliRunner().invoke(build_cli(default_registry()), ["skill"])
    assert result.exit_code == 0
    head, front, body = result.stdout.split("---\n", 2)
    assert head == ""
    assert front.startswith("name: steptrace\ndescription: ")
    assert "steptrace bisect <session id>" in body


def test_generated_options_map_to_input_fields(registry: OperationRegistry) -> None:
    result = runner.invoke(
        build_cli(registry),
        ["echo", "--text", "hi", "--times", "3", "--shout", "--suffix", "!", "--json"],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(plain(result)) == {"result": "HI HI HI!"}


def test_required_field_is_enforced(registry: OperationRegistry) -> None:
    result = runner.invoke(build_cli(registry), ["echo"])
    assert result.exit_code == 2
    assert "--text" in plain(result)


def test_operation_error_exits_with_message(registry: OperationRegistry) -> None:
    result = runner.invoke(build_cli(registry), ["echo", "--text", "x", "--times", "0"])
    assert result.exit_code == 1
    assert "times must be at least 1" in plain(result)
