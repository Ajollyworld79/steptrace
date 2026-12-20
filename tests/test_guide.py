"""docs/user-guide.md stays in step with the commands it describes."""

import re
from pathlib import Path

from typer.main import get_command

from steptrace.cli import build_cli
from steptrace.operations import default_registry

GUIDE = (Path(__file__).resolve().parents[1] / "docs" / "user-guide.md").read_text()


def _slug(heading: str) -> str:
    """GitHub's anchor for a heading (the UI's Guide page makes the same ones)."""
    kept = re.sub(r"[^\w\s-]", "", heading.lower())
    return re.sub(r"\s", "-", kept.strip())


def test_guide_describes_every_command() -> None:
    cli = get_command(build_cli(default_registry()))
    commands = cli.commands  # type: ignore[attr-defined]
    missing = [name for name in commands if f"`steptrace {name}`" not in GUIDE]
    assert missing == []


def test_guide_links_point_at_its_headings() -> None:
    anchors = {_slug(h) for h in re.findall(r"^#+ (.+)$", GUIDE, re.MULTILINE)}
    links = re.findall(r"\]\(#([^)]+)\)", GUIDE)
    assert links
    assert [link for link in links if link not in anchors] == []
