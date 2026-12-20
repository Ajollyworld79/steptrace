from pathlib import Path

import pytest

from steptrace.adapters.claude_code import ClaudeCodeAdapter
from steptrace.adapters.codex import CodexAdapter
from steptrace.adapters.spec import load_spec
from steptrace.model import Run
from tests.fixtures import CLAUDE_SESSION, CODEX_SESSION, write_claude_session, write_codex_session


@pytest.fixture
def claude_run(tmp_path: Path) -> Run:
    return ClaudeCodeAdapter().parse(write_claude_session(tmp_path / "projects"))


@pytest.fixture
def codex_run(tmp_path: Path) -> Run:
    return CodexAdapter().parse(write_codex_session(tmp_path / "codex"))


def _shape(run: Run) -> list[tuple[str, str | None, str, str | None]]:
    return [(s.kind, s.tool, s.side_effects, s.status) for s in run.steps]


class TestClaudeCode:
    def test_metadata(self, claude_run: Run) -> None:
        assert claude_run.id == f"claude-code:{CLAUDE_SESSION}"
        assert claude_run.title == "Parser fix"  # custom title beats ai-title and first prompt
        assert claude_run.cwd == "/tmp/demo"
        assert claude_run.git_branch == "main"
        assert claude_run.version == "2.1.300"

    def test_timeline(self, claude_run: Run) -> None:
        assert _shape(claude_run) == [
            ("user", None, "none", None),
            ("reasoning", None, "none", None),
            ("assistant", None, "none", None),
            ("tool", "Edit", "files", "ok"),
            ("tool", "Bash", "opaque", "ok"),
            ("tool", "Write", "files", "ok"),
            ("tool", "Edit", "none", "error"),
            ("event", None, "none", None),
            ("event", None, "none", None),
            ("assistant", None, "none", None),
            ("user", None, "none", None),
        ]
        assert [s.index for s in claude_run.steps] == list(range(11))
        assert claude_run.steps[0].summary == "Fix the parser"
        assert claude_run.steps[9].sidechain

    def test_parallel_tool_result_is_joined_and_edit_effects_read(self, claude_run: Run) -> None:
        edit = claude_run.steps[3]
        assert edit.status == "ok"  # its result sits on a side branch
        assert len(edit.sources) == 2
        [effect] = edit.effects
        assert (effect.path, effect.op, effect.added, effect.removed) == (
            "/tmp/demo/parser.py",
            "update",
            2,
            1,
        )
        assert effect.before_known
        assert effect.after_known

    def test_write_creates_file(self, claude_run: Run) -> None:
        [effect] = claude_run.steps[5].effects
        assert (effect.op, effect.added, effect.after_known, effect.before_known) == (
            "add",
            2,
            True,
            False,
        )

    def test_rewound_branch_is_excluded_and_reported(self, claude_run: Run) -> None:
        assert "Try another approach" not in [s.summary for s in claude_run.steps]
        assert claude_run.diagnostics.abandoned_entries == 2
        assert any("abandoned branches" in w for w in claude_run.diagnostics.warnings)

    def test_drift_is_recorded_not_fatal(self, claude_run: Run) -> None:
        d = claude_run.diagnostics
        assert d.unknown_entry_types == {"brand-new-type": 1}
        assert d.unknown_fields == {"user": ["newField"]}
        assert d.unparsable_lines == 1
        assert d.version_tested

    def test_counts(self, claude_run: Run) -> None:
        c = claude_run.counts
        got = (c.steps, c.tool_calls, c.file_changes, c.files_touched, c.opaque_steps, c.errors)
        assert got == (11, 4, 2, 2, 1, 1)

    def test_detail_has_input_result_and_diff(self, claude_run: Run) -> None:
        detail = ClaudeCodeAdapter().detail(claude_run, claude_run.steps[3])
        assert detail.input == {
            "file_path": "/tmp/demo/parser.py",
            "old_string": "b",
            "new_string": "c\nd",
        }
        assert detail.result == "Edited"
        [diff] = detail.diffs
        assert "-b\n+c\n+d" in diff.diff
        reasoning = ClaudeCodeAdapter().detail(claude_run, claude_run.steps[1])
        assert reasoning.input == "Look at parser.py"


class TestCodex:
    def test_metadata(self, codex_run: Run) -> None:
        assert codex_run.id == f"codex:{CODEX_SESSION}"
        assert codex_run.title == "Feature work"  # from session_index.jsonl
        assert codex_run.git_commit == "abc123def"
        assert codex_run.version == "0.150.0"

    def test_timeline(self, codex_run: Run) -> None:
        assert _shape(codex_run) == [
            ("user", None, "none", None),
            ("reasoning", None, "none", None),
            ("tool", "apply_patch", "none", "ok"),
            ("file_change", None, "files", "ok"),
            ("tool", "exec", "opaque", "ok"),
            ("file_change", None, "files", "ok"),
            ("tool", "exec_command", "opaque", "ok"),
            ("tool", "apply_patch", "none", "error"),
            ("tool", "apply_patch", "opaque", "ok"),
            ("file_change", None, "files", "ok"),
            ("assistant", None, "none", None),
            ("event", None, "none", None),
            ("event", None, "none", "error"),
        ]
        assert codex_run.steps[2].summary == "/tmp/demo/a.py"
        assert codex_run.steps[6].summary == "pytest"

    def test_file_changes_point_at_enclosing_call(self, codex_run: Run) -> None:
        assert codex_run.steps[3].parent == 2
        assert codex_run.steps[5].parent == 4  # a patch applied from inside exec code
        assert codex_run.steps[9].parent is None

    def test_effects(self, codex_run: Run) -> None:
        summary = [
            (e.path, e.op, e.added, e.removed, e.move_to)
            for i in (3, 5, 9)
            for e in codex_run.steps[i].effects
        ]
        assert summary == [
            ("/tmp/demo/a.py", "update", 1, 1, None),
            ("/tmp/demo/b.py", "add", 3, 0, None),
            ("/tmp/demo/c.py", "delete", 0, 1, None),
            ("/tmp/demo/d.py", "move", 0, 0, "/tmp/demo/e.py"),
        ]

    def test_patch_without_file_change_is_flagged(self, codex_run: Run) -> None:
        assert any("c5" in w and "no FileChange" in w for w in codex_run.diagnostics.warnings)

    def test_drift_is_recorded_not_fatal(self, codex_run: Run) -> None:
        d = codex_run.diagnostics
        assert d.unknown_entry_types == {"response_item:brand_new": 1, "item:NewItemType": 1}
        assert d.unparsable_lines == 1

    def test_detail(self, codex_run: Run) -> None:
        call = CodexAdapter().detail(codex_run, codex_run.steps[6])
        assert call.input == {"cmd": "pytest", "workdir": "/tmp/demo"}
        assert call.result == "2 passed"
        change = CodexAdapter().detail(codex_run, codex_run.steps[5])
        assert [d.op for d in change.diffs] == ["add", "delete"]
        assert "+1\n+2\n+3" in change.diffs[0].diff
        assert "-old" in change.diffs[1].diff


class TestSpec:
    @pytest.mark.parametrize(
        ("version", "tested"),
        [("2.1.284", True), ("2.1.335", True), ("2.1.400", False), ("2.0.9", False), (None, False)],
    )
    def test_version_range(self, version: str | None, tested: bool) -> None:
        assert load_spec("claude_code").version_tested(version) is tested

    def test_codex_minor_precision(self) -> None:
        spec = load_spec("codex")
        assert spec.version_tested("0.154.9-alpha.1")
        assert not spec.version_tested("0.155.0")

    def test_tool_classification_with_prefixes(self) -> None:
        spec = load_spec("claude_code")
        assert spec.classify_tool("Edit") == "files"
        assert spec.classify_tool("mcp__ccd_turn__wrap_up") == "none"  # specific prefix wins
        assert spec.classify_tool("mcp__github__create_pr") == "unknown"
        assert spec.classify_tool("TotallyNewTool") == "unknown"
