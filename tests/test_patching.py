import pytest

from steptrace.patching import (
    PatchChunk,
    PatchError,
    Replacement,
    apply,
    apply_chunks,
    apply_replacements,
    as_saved,
    hunks_from_structured,
    hunks_from_unified,
)


def test_structured_hunk_replaces_lines() -> None:
    hunks = hunks_from_structured(
        [
            {
                "oldStart": 1,
                "oldLines": 2,
                "newStart": 1,
                "newLines": 3,
                "lines": [" a", "-b", "+c", "+d"],
            }
        ]
    )
    assert apply("a\nb\n", hunks).text == "a\nc\nd\n"


def test_unified_diff_with_several_hunks_tracks_line_shift() -> None:
    old = "".join(f"{i}\n" for i in range(1, 21))
    diff = "@@ -2,1 +2,3 @@\n-2\n+2a\n+2b\n+2c\n@@ -10,1 +12,1 @@\n-10\n+ten\n"
    result = apply(old, hunks_from_unified(diff))
    lines = result.text.splitlines()
    assert lines[1:4] == ["2a", "2b", "2c"]
    assert lines[11] == "ten"
    assert result.max_offset == 0


def test_hunk_that_drifted_is_found_nearby() -> None:
    old = "x\ny\nhead\nb\n"  # two lines were inserted above where the hunk expects "head"
    result = apply(old, hunks_from_unified("@@ -1,2 +1,2 @@\n head\n-b\n+B\n"))
    assert result.text == "x\ny\nhead\nB\n"
    assert result.max_offset == 2


def test_non_matching_hunk_fails() -> None:
    with pytest.raises(PatchError, match="does not match"):
        apply("a\nb\n", hunks_from_unified("@@ -1,1 +1,1 @@\n-zzz\n+y\n"))


def test_no_newline_markers() -> None:
    diff = "@@ -1 +1 @@\n-old\n\\ No newline at end of file\n+new\n"
    assert apply("old", hunks_from_unified(diff)).text == "new\n"
    drop = "@@ -1 +1 @@\n-old\n+new\n\\ No newline at end of file\n"
    assert apply("old\n", hunks_from_unified(drop)).text == "new"


def test_patch_creating_content_in_empty_file() -> None:
    assert apply("", hunks_from_unified("@@ -0,0 +1,2 @@\n+a\n+b\n")).text == "a\nb\n"


def test_blank_context_line_without_leading_space() -> None:
    # Some writers strip the space of an empty context line.
    diff = "@@ -1,3 +1,3 @@\n a\n\n-c\n+C\n"
    assert apply("a\n\nc\n", hunks_from_unified(diff)).text == "a\n\nC\n"


TWO_FUNCTIONS = "def f():\n    return 1\n\ndef g():\n    return 1\n"


@pytest.mark.parametrize(
    ("text", "chunks", "after"),
    [
        # The anchor line picks the second of two identical lines.
        (
            TWO_FUNCTIONS,
            [PatchChunk("def g():", ("    return 1",), ("    return 2",))],
            TWO_FUNCTIONS[:-2] + "2\n",
        ),
        # Without an anchor, chunks apply in order, each after the one before.
        (
            TWO_FUNCTIONS,
            [
                PatchChunk(None, ("    return 1",), ("    return 3",)),
                PatchChunk(None, ("    return 1",), ("    return 4",)),
            ],
            "def f():\n    return 3\n\ndef g():\n    return 4\n",
        ),
        # A chunk without old lines is appended; the result ends with a newline.
        ("a", [PatchChunk(None, (), ("z",))], "a\nz\n"),
        # An end-of-file chunk matches the last lines.
        ("x\ny\nx\n", [PatchChunk(None, ("x",), ("X",), end_of_file=True)], "x\ny\nX\n"),
        # Trailing whitespace and typographic quotes do not stop a match.
        (
            "say(\u201chi\u201d)  \n",
            [PatchChunk(None, ('say("hi")',), ("say('hi')",))],
            "say('hi')\n",
        ),
    ],
)
def test_patch_chunks_apply_like_codex(text: str, chunks: list[PatchChunk], after: str) -> None:
    assert apply_chunks(text, chunks) == after


def test_patch_chunk_with_a_missing_anchor_fails() -> None:
    with pytest.raises(PatchError, match="anchor"):
        apply_chunks("a\n", [PatchChunk("nope", ("a",), ("b",))])


def test_replacements_need_one_place_unless_all() -> None:
    assert apply_replacements("a b a", [Replacement("b", "c")]) == "a c a"
    assert apply_replacements(None, [Replacement("", "new\n")]) == "new\n"
    assert apply_replacements("a b a", [Replacement("a", "x", all=True)]) == "x b x"
    with pytest.raises(PatchError, match="2 times"):
        apply_replacements("a b a", [Replacement("a", "x")])
    with pytest.raises(PatchError, match="not in the file"):
        apply_replacements("a", [Replacement("z", "x")])


def test_split_emoji_halves_are_saved_as_replacement_characters() -> None:
    assert as_saved("\udfac x \U0001f3ac") == "\ufffd x \U0001f3ac"
