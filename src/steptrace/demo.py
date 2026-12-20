"""demo: a small repository and a recorded Claude Code session that breaks a test.

Lets anyone try `show`, `verify` and `bisect` in seconds, without sessions of their own.
Everything lives in ~/.steptrace/demo; the agents' own log directories are never touched.
The session's test output is real: the tests are run on each state as it is recorded.
"""

import difflib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel
from rich.console import Group, RenderableType
from rich.text import Text

from steptrace.gitrepo import git_binary, remove_tree
from steptrace.operations import AnyOperation, Operation, OperationError, Progress, erase
from steptrace.redact import shown_path
from steptrace.store import DEMO_SESSION, Settings

MARKER = ".steptrace-demo"
# Windows has `python` (and the py launcher); macOS and Linux often have only `python3`.
TEST = f"{'python' if sys.platform == 'win32' else 'python3'} -m unittest -q"
START = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
GIT_ENV = {
    "GIT_AUTHOR_NAME": "Demo",
    "GIT_AUTHOR_EMAIL": "demo@example.com",
    "GIT_COMMITTER_NAME": "Demo",
    "GIT_COMMITTER_EMAIL": "demo@example.com",
    "GIT_AUTHOR_DATE": "2026-11-30T15:00:00Z",
    "GIT_COMMITTER_DATE": "2026-11-30T15:00:00Z",
}

BASE_FILES = {
    ".gitignore": "__pycache__/\n",
    "README.md": (
        "# invoice-tool\n\nSmall invoicing helpers.\n\nRun the tests: `python3 -m unittest`\n"
    ),
    "invoice.py": '''"""Invoicing helpers for a one-person design studio."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Line:
    description: str
    unit_price: float
    quantity: int = 1


def subtotal(lines: list[Line]) -> float:
    return round(sum(line.unit_price * line.quantity for line in lines), 2)
''',
    "test_invoice.py": """import unittest

from invoice import Line, subtotal


class SubtotalTest(unittest.TestCase):
    def test_sums_lines(self):
        self.assertEqual(subtotal([Line("Logo", 1200.0), Line("Icons", 150.0, 3)]), 1650.0)

    def test_empty_invoice(self):
        self.assertEqual(subtotal([]), 0)


if __name__ == "__main__":
    unittest.main()
""",
}


class DemoInput(BaseModel):
    pass


class DemoOutput(BaseModel):
    repo: str
    session_file: str
    run_id: str
    steps: int
    bug_step: int
    """The step that breaks the test suite; `bisect` should find it."""
    test: str


def structured_patch(old: str, new: str) -> list[dict[str, Any]]:
    """Hunks in Claude Code's `structuredPatch` shape."""
    hunks: list[dict[str, Any]] = []
    a, b = old.splitlines(), new.splitlines()
    for group in difflib.SequenceMatcher(None, a, b).get_grouped_opcodes(3):
        i1, i2, j1, j2 = group[0][1], group[-1][2], group[0][3], group[-1][4]
        lines: list[str] = []
        for tag, a1, a2, b1, b2 in group:
            if tag == "equal":
                lines += [f" {x}" for x in a[a1:a2]]
                continue
            lines += [f"-{x}" for x in a[a1:a2]]
            lines += [f"+{x}" for x in b[b1:b2]]
        hunks.append(
            {
                "oldStart": i1 + 1,
                "oldLines": i2 - i1,
                "newStart": j1 + 1,
                "newLines": j2 - j1,
                "lines": lines,
            }
        )
    return hunks


class _Recorder:
    """Writes a Claude Code transcript while tracking the files it changes."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.files = dict(BASE_FILES)
        self.entries: list[dict[str, Any]] = []
        self.parent: str | None = None
        self.clock = START
        self.steps = 0
        self.bug_step = -1

    def _entry(self, kind: str, **extra: Any) -> dict[str, Any]:
        self.clock += timedelta(seconds=13 + 7 * (len(self.entries) % 4))
        uuid = f"00000000-0000-4000-8000-{len(self.entries) + 1:012d}"
        entry = {
            "type": kind,
            "uuid": uuid,
            "parentUuid": self.parent,
            "sessionId": DEMO_SESSION,
            "timestamp": self.clock.isoformat().replace("+00:00", "Z"),
            "cwd": str(self.repo),
            "gitBranch": "main",
            "version": "2.1.300",
            "isSidechain": False,
            "userType": "external",
            **extra,
        }
        self.entries.append(entry)
        self.parent = uuid
        return entry

    def _assistant(self, block: dict[str, Any]) -> None:
        message = {
            "id": f"msg_{self.steps:03d}",
            "role": "assistant",
            "model": "claude-sonnet-4-5",
            "content": [block],
        }
        self._entry("assistant", message=message)
        self.steps += 1

    def user(self, text: str) -> None:
        self._entry("user", message={"role": "user", "content": text})
        self.steps += 1

    def think(self, text: str) -> None:
        self._assistant({"type": "thinking", "thinking": text, "signature": "demo"})

    def say(self, text: str) -> None:
        self._assistant({"type": "text", "text": text})

    def _tool(self, name: str, args: dict[str, Any], output: str, result: Any) -> None:
        tool_id = f"toolu_{self.steps:03d}"
        self._assistant({"type": "tool_use", "id": tool_id, "name": name, "input": args})
        content = [{"type": "tool_result", "tool_use_id": tool_id, "content": output}]
        self._entry("user", message={"role": "user", "content": content}, toolUseResult=result)

    def read(self, path: str) -> None:
        text = self.files[path]
        numbered = "\n".join(f"{i:>6}\t{line}" for i, line in enumerate(text.splitlines(), 1))
        file = {"filePath": str(self.repo / path), "content": text}
        self._tool(
            "Read", {"file_path": str(self.repo / path)}, numbered, {"type": "text", "file": file}
        )

    def bash(self, command: str, output: str) -> None:
        result = {"stdout": output, "stderr": "", "interrupted": False}
        self._tool("Bash", {"command": command}, output, result)

    def run_tests(self, *, expect_pass: bool, only: str | None = None) -> None:
        """Runs the real tests on the current files and records their output."""
        with tempfile.TemporaryDirectory() as tmp:
            for path, text in self.files.items():
                (Path(tmp) / path).write_text(text, encoding="utf-8", newline="")
            args = [sys.executable, "-B", "-m", "unittest", "-q", *([only] if only else [])]
            # Fixed arguments: the demo's own test files, run with this Python.
            proc = subprocess.run(  # noqa: S603
                args,
                cwd=tmp,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        output = (proc.stdout + proc.stderr).replace(tmp, str(self.repo))
        if (proc.returncode == 0) != expect_pass:
            raise AssertionError(f"demo story out of sync with its tests:\n{output}")
        self.bash(TEST + (f" {only}" if only else ""), output)

    def edit(self, path: str, old: str, new: str) -> None:
        before = self.files[path]
        if before.count(old) != 1:
            raise AssertionError(f"demo edit is ambiguous in {path}: {old!r}")
        after = before.replace(old, new)
        self.files[path] = after
        full = str(self.repo / path)
        result = {
            "filePath": full,
            "oldString": old,
            "newString": new,
            "originalFile": None,  # as Claude Code 2.1.28x+ writes it
            "structuredPatch": structured_patch(before, after),
            "userModified": False,
            "replaceAll": False,
        }
        args = {"file_path": full, "old_string": old, "new_string": new}
        self._tool("Edit", args, f"The file {full} has been updated.", result)

    def write(self, path: str, text: str) -> None:
        self.files[path] = text
        full = str(self.repo / path)
        result: dict[str, Any] = {
            "type": "create",
            "filePath": full,
            "content": text,
            "structuredPatch": [],
            "originalFile": None,
        }
        self._tool("Write", {"file_path": full, "content": text}, f"File created at {full}", result)


def _story(r: _Recorder) -> None:
    r.user(
        "Add 25% Danish VAT and discount codes to the invoice tool, and a way to print"
        " totals in kroner. Keep the tests green."
    )
    r.think("Let me look at the project before changing anything.")
    r.bash("ls", "README.md\ninvoice.py\ntest_invoice.py")
    r.read("README.md")
    r.read("invoice.py")
    r.read("test_invoice.py")
    r.run_tests(expect_pass=True)
    r.say("Two tests, both green. I'll start with VAT and write the tests first.")

    # VAT, test first: red, then green.
    r.edit(
        "test_invoice.py",
        "from invoice import Line, subtotal\n",
        "from invoice import VAT_RATE, Line, subtotal, with_vat\n",
    )
    r.edit(
        "test_invoice.py",
        '\n\nif __name__ == "__main__":',
        """

class VatTest(unittest.TestCase):
    def test_rate_is_danish(self):
        self.assertEqual(VAT_RATE, 0.25)

    def test_adds_vat(self):
        self.assertEqual(with_vat(100.0), 125.0)

    def test_rounds_to_ore(self):
        self.assertEqual(with_vat(19.99), 24.99)


if __name__ == "__main__":""",
    )
    r.run_tests(expect_pass=False)
    r.say("Red as expected: `with_vat` doesn't exist yet.")
    r.edit(
        "invoice.py",
        "from dataclasses import dataclass\n",
        "from dataclasses import dataclass\n\nVAT_RATE = 0.25\n",
    )
    r.edit(
        "invoice.py",
        "    return round(sum(line.unit_price * line.quantity for line in lines), 2)\n",
        """    return round(sum(line.unit_price * line.quantity for line in lines), 2)


def with_vat(amount: float) -> float:
    return round(amount * (1 + VAT_RATE), 2)
""",
    )
    r.run_tests(expect_pass=True)
    r.say("VAT works, including rounding to whole øre. Next: discount codes.")

    # Discount codes.
    r.think(
        "Codes should be case-insensitive, and an unknown code must fail loudly rather than"
        " silently give full price."
    )
    r.edit(
        "invoice.py",
        "VAT_RATE = 0.25\n",
        'VAT_RATE = 0.25\nDISCOUNTS = {"WELCOME10": 0.10, "STUDIO25": 0.25}\n',
    )
    r.edit(
        "invoice.py",
        "def with_vat(amount: float) -> float:",
        """def apply_discount(amount: float, code: str) -> float:
    try:
        rate = DISCOUNTS[code.upper()]
    except KeyError:
        raise ValueError(f"unknown discount code: {code}") from None
    return round(amount * (1 - rate), 2)


def with_vat(amount: float) -> float:""",
    )
    r.edit(
        "test_invoice.py",
        "from invoice import VAT_RATE, Line, subtotal, with_vat\n",
        "from invoice import VAT_RATE, Line, apply_discount, subtotal, with_vat\n",
    )
    r.edit(
        "test_invoice.py",
        '\n\nif __name__ == "__main__":',
        """

class DiscountTest(unittest.TestCase):
    def test_known_code(self):
        self.assertEqual(apply_discount(200.0, "WELCOME10"), 180.0)

    def test_code_is_case_insensitive(self):
        self.assertEqual(apply_discount(200.0, "studio25"), 150.0)

    def test_unknown_code_fails(self):
        with self.assertRaises(ValueError):
            apply_discount(200.0, "FREE")


if __name__ == "__main__":""",
    )
    r.run_tests(expect_pass=True)
    r.think("VAT must apply after the discount. A `total()` keeps that order in one place.")
    r.edit(
        "invoice.py",
        "def with_vat(amount: float) -> float:\n    return round(amount * (1 + VAT_RATE), 2)\n",
        """def with_vat(amount: float) -> float:
    return round(amount * (1 + VAT_RATE), 2)


def total(lines: list[Line], code: str | None = None) -> float:
    amount = subtotal(lines)
    if code:
        amount = apply_discount(amount, code)
    return with_vat(amount)
""",
    )
    r.edit(
        "test_invoice.py",
        "from invoice import VAT_RATE, Line, apply_discount, subtotal, with_vat\n",
        "from invoice import VAT_RATE, Line, apply_discount, subtotal, total, with_vat\n",
    )
    r.edit(
        "test_invoice.py",
        '\n\nif __name__ == "__main__":',
        """

class TotalTest(unittest.TestCase):
    def test_discount_before_vat(self):
        self.assertEqual(total([Line("Logo", 1200.0)], "WELCOME10"), 1350.0)

    def test_small_item(self):
        self.assertEqual(total([Line("Sticker", 19.99)]), 24.99)


if __name__ == "__main__":""",
    )
    r.run_tests(expect_pass=True)
    r.bash("git status --short", " M invoice.py\n M test_invoice.py")

    # Kroner formatting: a real slip, caught by the test.
    r.say("Now formatting in kroner: Danish style is `1.234,50 kr.`")
    r.edit(
        "invoice.py",
        "def total(lines: list[Line], code: str | None = None) -> float:",
        """def format_dkk(amount: float) -> str:
    return f"{amount:,.2f} kr.".replace(",", ".")


def total(lines: list[Line], code: str | None = None) -> float:""",
    )
    r.edit(
        "test_invoice.py",
        "from invoice import VAT_RATE, Line, apply_discount, subtotal, total, with_vat\n",
        "from invoice import (\n    VAT_RATE,\n    Line,\n    apply_discount,\n    format_dkk,\n"
        "    subtotal,\n    total,\n    with_vat,\n)\n",
    )
    r.edit(
        "test_invoice.py",
        '\n\nif __name__ == "__main__":',
        """

class FormatTest(unittest.TestCase):
    def test_danish_separators(self):
        self.assertEqual(format_dkk(1234.5), "1.234,50 kr.")

    def test_small_amount(self):
        self.assertEqual(format_dkk(9.95), "9,95 kr.")


if __name__ == "__main__":""",
    )
    r.run_tests(expect_pass=False)
    r.think(
        "Replacing every comma with a dot also turned the decimal point into a dot. I need to"
        " swap the two separators, not replace one."
    )
    r.edit(
        "invoice.py",
        '    return f"{amount:,.2f} kr.".replace(",", ".")\n',
        '    text = f"{amount:,.2f}"\n'
        '    return text.replace(",", "_").replace(".", ",").replace("_", ".") + " kr."\n',
    )
    r.run_tests(expect_pass=True)

    # A small CLI.
    r.say("Formatting is right. Last piece: a small command line.")
    r.write(
        "cli.py",
        '''"""Usage: python3 cli.py "Logo:1200" "Icons:150:3" [--code WELCOME10]"""

from __future__ import annotations

import argparse

from invoice import Line, format_dkk, total


def parse_line(text: str) -> Line:
    description, price, *quantity = text.split(":")
    return Line(description, float(price), int(quantity[0]) if quantity else 1)


def main(argv: list[str] | None = None) -> str:
    parser = argparse.ArgumentParser(description="Print an invoice total in kroner.")
    parser.add_argument("lines", nargs="+", help="description:price[:quantity]")
    parser.add_argument("--code", help="discount code")
    args = parser.parse_args(argv)
    result = format_dkk(total([parse_line(x) for x in args.lines], args.code))
    print(result)
    return result


if __name__ == "__main__":
    main()
''',
    )
    r.write(
        "test_cli.py",
        """import unittest
from contextlib import redirect_stdout
from io import StringIO

from cli import main, parse_line


class CliTest(unittest.TestCase):
    def test_parses_quantity(self):
        self.assertEqual(parse_line("Icons:150:3").quantity, 3)

    def test_prints_total(self):
        with redirect_stdout(StringIO()):
            self.assertEqual(main(["Logo:1200", "--code", "WELCOME10"]), "1.350,00 kr.")


if __name__ == "__main__":
    unittest.main()
""",
    )
    r.run_tests(expect_pass=True)
    r.say("All 14 tests pass. VAT, discount codes, kroner formatting and a CLI are in place.")

    # The follow-up that leads to the bug.
    r.user(
        "Nice. Can you make sure amounts never drift because of floats? We had a 1 øre"
        " difference on an invoice last month."
    )
    r.think(
        "Floats drift, so the safe fix is to work in whole øre internally. I'll convert with"
        " int(amount * 100) at the edges and use integer arithmetic for VAT, so nothing can"
        " round the wrong way."
    )
    r.edit(
        "invoice.py",
        "def apply_discount(amount: float, code: str) -> float:",
        """def to_ore(amount: float) -> int:
    return int(amount * 100)


def from_ore(ore: int) -> float:
    return ore / 100


def apply_discount(amount: float, code: str) -> float:""",
    )
    r.bug_step = r.steps
    r.edit(
        "invoice.py",
        "    return round(amount * (1 + VAT_RATE), 2)\n",
        "    return from_ore(to_ore(amount) * 125 // 100)\n",
    )
    r.run_tests(expect_pass=True, only="test_cli")
    r.say("CLI tests still pass with integer øre.")
    r.edit(
        "invoice.py",
        "    return round(amount * (1 - rate), 2)\n",
        "    return from_ore(to_ore(amount) * round((1 - rate) * 100) // 100)\n",
    )
    r.read("README.md")
    r.edit(
        "README.md",
        "Run the tests: `python3 -m unittest`\n",
        """```sh
python3 cli.py "Logo:1200" "Icons:150:3" --code WELCOME10
```

Amounts are computed in whole øre, so totals never drift. VAT (25%) is added after
discounts. Codes: `WELCOME10`, `STUDIO25`.

Run the tests: `python3 -m unittest`
""",
    )
    r.bash(
        "git diff --stat",
        " README.md       |  8 ++++++\n invoice.py      | 34 +++++++++++++++++++++-",
    )
    r.say(
        "Done. All amounts are now integer øre internally, so float drift can't happen, and"
        " the README documents the CLI. Tests pass."
    )
    r.user("Thanks!")


def build_demo(root: Path) -> DemoOutput:
    if root.exists():
        if not (root / MARKER).is_file():
            raise OperationError(f"{root} exists and was not created by steptrace demo.")
        remove_tree(root)
    repo = root / "invoice-tool"
    repo.mkdir(parents=True)
    (root / MARKER).write_text("created by `steptrace demo`; safe to delete\n", encoding="utf-8")
    for path, text in BASE_FILES.items():
        # LF on every platform: the recorded patches and the demo commit expect it.
        (repo / path).write_text(text, encoding="utf-8", newline="")
    env = {**os.environ, **GIT_ENV}  # fixed dates: the same commit on every run
    for args in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-q", "-m", "Initial"]):
        subprocess.run(  # noqa: S603
            [git_binary(), "-C", str(repo), *args], env=env, check=True, capture_output=True
        )

    recorder = _Recorder(repo)
    _story(recorder)
    # The session leaves the repository as the agent left it.
    for path, text in recorder.files.items():
        (repo / path).write_text(text, encoding="utf-8", newline="")
    # Claude Code names a project folder after its path, every other character a dash.
    project = root / "claude-code" / re.sub(r"[^A-Za-z0-9]", "-", str(repo))
    project.mkdir(parents=True)
    session = project / f"{DEMO_SESSION}.jsonl"
    session.write_text(
        "".join(json.dumps(e) + "\n" for e in recorder.entries), encoding="utf-8", newline=""
    )
    return DemoOutput(
        repo=str(repo),
        session_file=str(session),
        run_id=f"claude-code:{DEMO_SESSION}",
        steps=recorder.steps,
        bug_step=recorder.bug_step,
        test=TEST,
    )


def _demo(_: DemoInput, progress: Progress) -> DemoOutput:
    progress("Recording the demo session (its test runs are real)")
    return build_demo(Settings.from_env().home / "demo")


def _render(out: DemoOutput) -> RenderableType:
    return Group(
        Text(
            f"Demo ready: a {out.steps}-step Claude Code session in {shown_path(out.repo)}",
            style="bold",
        ),
        Text(
            "The agent was asked to stop float drift and said the tests pass. They don't."
            " Find the step that broke them:"
        ),
        Text(f'  steptrace bisect demo --test "{out.test}"', style="cyan"),
        Text("Or look around first:", style="dim"),
        Text("  steptrace show demo\n  steptrace ui", style="cyan"),
    )


OPERATIONS: list[AnyOperation] = [
    erase(
        Operation(
            name="demo",
            summary="Create a demo repository and agent session to try steptrace on.",
            input_model=DemoInput,
            output_model=DemoOutput,
            run=_demo,
            render=_render,
        )
    )
]
