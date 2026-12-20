import json
import sys
from pathlib import Path

import click
import pytest
from typer.testing import CliRunner

from steptrace.cli import build_cli
from steptrace.operations import default_registry, no_progress
from steptrace.redact import MASK, redact_text, shell_path, shown_path
from steptrace.run_ops import StepInput
from steptrace.test_commands import TestsInput as SuggestInput
from steptrace.test_commands import _tests
from tests.fixtures import write_claude_session

GITHUB = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
ANTHROPIC = "sk-ant-api03-" + "x" * 40


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"GITHUB_TOKEN={GITHUB} gh pr list", f"GITHUB_TOKEN={MASK} gh pr list"),
        (f"key is {ANTHROPIC}.", f"key is {MASK}."),
        ("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG", f"AWS_SECRET_ACCESS_KEY={MASK}"),
        ('DB_PASSWORD="hunter2hunter2"', f'DB_PASSWORD="{MASK}"'),
        ('{"api_key": "abcd1234efgh5678"}', f'{{"api_key": "{MASK}"}}'),
        ("client_secret = 'Zm9vYmFyYmF6cXV4'", f"client_secret = '{MASK}'"),
        ("Authorization: Bearer abc.def-ghi_jkl.mnop", f"Authorization: Bearer {MASK}"),
        ("postgres://app:s3cretpw@db:5432/x", f"postgres://app:{MASK}@db:5432/x"),
        ("http://127.0.0.1:8770/?token=6zJ4DJl1pqp7jTbL", f"http://127.0.0.1:8770/?token={MASK}"),
        ("-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----\nok", f"{MASK}\nok"),
        # Secret-named command-line flags, with a space, `=` or quotes.
        ("deploy --password hunter2 --env prod", f"deploy --password {MASK} --env prod"),
        ("deploy --password=hunter2", f"deploy --password={MASK}"),
        ("tool --api-key abcd1234efgh --x", f"tool --api-key {MASK} --x"),
        ("tool --auth-token=abcd1234", f"tool --auth-token={MASK}"),
        ('tool --client-secret "two words here"', f'tool --client-secret "{MASK}"'),
        # Lower-case environment variables.
        ("export my_token=abcd1234efgh && run", f"export my_token={MASK} && run"),
        ("db_password='hunter2hunter2'", f"db_password='{MASK}'"),
        # Unquoted YAML.
        ("db:\n  password: hunter2hunter2\n  port: 5432", f"db:\n  password: {MASK}\n  port: 5432"),
        ("api_key: abcd1234efgh5678  # prod", f"api_key: {MASK}  # prod"),
        # `curl -u` and `mysql -p`.
        ("curl -u admin:s3cretpw https://x.test", f"curl -u admin:{MASK} https://x.test"),
        ("curl --user=admin:s3cretpw https://x.test", f"curl --user=admin:{MASK} https://x.test"),
        ("mysql -u root -phunter2hunter2 app", f"mysql -u root -p{MASK} app"),
        # API-key header and the `token` Authorization scheme.
        (
            "curl -H 'x-api-key: abcd1234efgh5678' https://x.test",
            f"curl -H 'x-api-key: {MASK}' https://x.test",
        ),
        ('"Authorization": "token abcdef0123456789"', f'"Authorization": "token {MASK}"'),
        ("Authorization: token abcdef0123456789", f"Authorization: token {MASK}"),
    ],
)
def test_masks_credentials(text: str, expected: str) -> None:
    assert redact_text(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "commit 895ea30247c1d6e2f3a4b5c6d7e8f9a0b1c2d3e4",
        "session 11111111-aaaa-4bbb-8ccc-dddddddddddd",
        "max_tokens: 4096, tokenizer: 'cl100k_base'",
        'password = request.form["password"]',
        "export GITHUB_TOKEN=$GITHUB_TOKEN",
        "def get_token(self) -> str:",
        "/Users/me/.venv/bin/pytest -q tests/test_auth_token_refresh.py",
        "fetch(path, { credentials: 'same-origin' })",
        "chromium --password-store=basic --use-mock-keychain-for-tests",
        'url = "postgresql://"+enc(pg.PGUSER)+":"+enc(pg.PGPASSWORD)+"@"+host',
        "DATABASE_URL=postgresql://app:${PGPASSWORD}@db/app",
        "docker login --username bob --password-stdin",
        "deploy --password $DEPLOY_PASSWORD --token-file /etc/deploy/token",
        "pass --token ok",
        "password: str",
        "password: SecretStr",
        "    token: string,",
        "password: str = field(repr=False)",
        "api_key=settings.api_key and my_token=self.token",
        "connect(host, password=get_password_from_env())",
        "run --pwd /home/user/project/directory",
        "pwd=/home/user/project/directory",
        "mysql -p mydb",
        "curl -u admin https://x.test",
        "Authorization: Bearer $TOKEN and the token abcdefghijklmnop is a word",
    ],
)
def test_leaves_ordinary_text_alone(text: str) -> None:
    assert redact_text(text) == text


@pytest.mark.skipif(sys.platform != "win32", reason="Windows home folders")
def test_windows_home_is_shown_as_tilde(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("USERPROFILE", r"C:\Users\ann")
    assert shown_path(r"C:\Users\ann\.steptrace\demo") == r"~\.steptrace\demo"
    assert shown_path(r"C:\Users\annika\x") == r"C:\Users\annika\x"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX home folders and shell quoting")
def test_paths_are_shown_relative_to_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", "/Users/ann")
    assert shown_path("/Users/ann/.steptrace/demo") == "~/.steptrace/demo"
    assert shown_path("/Users/ann") == "~"
    assert shown_path("/Users/annika/x") == "/Users/annika/x"
    assert shown_path(None) == "-"
    # Pasted into a shell, the quoted rest still expands from `~/`.
    assert shell_path("/Users/ann/my repo") == "~/'my repo'"
    assert shell_path("/tmp/my repo") == "'/tmp/my repo'"


@pytest.fixture
def leaky_session(env: Path) -> Path:
    """The fixture session with credentials in a shell command and its output."""
    path = write_claude_session(env / "claude" / "projects")
    text = path.read_text()
    text = text.replace('"pytest -q"', f'"GITHUB_TOKEN={GITHUB} pytest -q"')
    text = text.replace('"1 passed"', f'"1 passed, used {ANTHROPIC}"')
    path.write_text(text)
    return path


def test_every_surface_masks_session_secrets(leaky_session: Path) -> None:
    step = default_registry().get("step").execute(StepInput(run="1111", index=4), no_progress)
    shown = step.model_dump_json()
    assert GITHUB not in shown
    assert ANTHROPIC not in shown
    assert shown.count(MASK) >= 2
    cli = CliRunner().invoke(build_cli(default_registry()), ["step", "1111", "4", "--json"])
    assert cli.exit_code == 0, cli.output
    assert GITHUB not in cli.output
    assert MASK in json.loads(click.unstyle(cli.output))["input"]["command"]


def test_commands_with_credentials_are_not_suggested(leaky_session: Path) -> None:
    out = _tests(SuggestInput(run="1111"), no_progress)
    assert all("pytest -q" not in c.command for c in out.commands)


def test_commands_without_credentials_are_suggested(env: Path) -> None:
    write_claude_session(env / "claude" / "projects")
    out = _tests(SuggestInput(run="1111"), no_progress)
    assert out.commands[0].command == "pytest -q"
