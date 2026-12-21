"""Applies agent patches (Claude structuredPatch hunks, Codex unified diffs, omp numbered
diffs) to file text.

Text is handled as lines without terminators plus a trailing-newline flag, so a patch that
only lists line contents (as Claude's hunks do) applies without guessing about newlines.
"""

import re
from array import array
from dataclasses import dataclass, field
from typing import Any

MAX_OFFSET = 200
"""How far a hunk may have drifted from its stated line before we give up."""


class PatchError(Exception):
    pass


@dataclass(frozen=True)
class Hunk:
    old_start: int
    """1-based first line of the hunk in the old text (0 when the old side is empty)."""
    old: tuple[str, ...]
    new: tuple[str, ...]
    old_no_newline: bool = False
    new_no_newline: bool = False


@dataclass
class Text:
    lines: list[str] = field(default_factory=list)
    trailing_newline: bool = True

    @classmethod
    def parse(cls, text: str) -> "Text":
        if text == "":
            return cls([], trailing_newline=False)
        trailing = text.endswith("\n")
        body = text[:-1] if trailing else text
        return cls(body.split("\n"), trailing)

    def render(self) -> str:
        if not self.lines:
            return ""
        return "\n".join(self.lines) + ("\n" if self.trailing_newline else "")


def hunks_from_structured(hunks: list[dict[str, object]]) -> list[Hunk]:
    """Claude Code's structuredPatch: [{oldStart, oldLines, newStart, newLines, lines}]."""
    out = []
    for h in hunks:
        lines = h.get("lines")
        start = h.get("oldStart")
        if not isinstance(lines, list) or not isinstance(start, int):
            raise PatchError("malformed structuredPatch hunk")
        old, new, old_nl, new_nl = _split_lines([str(line) for line in lines])
        out.append(Hunk(start, tuple(old), tuple(new), old_nl, new_nl))
    return out


_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def hunks_from_unified(diff: str) -> list[Hunk]:
    """A unified diff body (file headers optional)."""
    out: list[Hunk] = []
    start: int | None = None
    body: list[str] = []
    for line in diff.split("\n"):
        if line.startswith(("--- ", "+++ ")) and start is None:
            continue
        match = _HEADER.match(line)
        if match:
            if start is not None:
                out.append(_hunk(start, body))
            start, body = int(match.group(1)), []
        elif start is not None and line != "":
            body.append(line)
        elif start is not None:
            body.append(" ")  # a blank context line whose leading space was stripped
    if start is not None:
        out.append(_hunk(start, body))
    return out


_NUMBERED = re.compile(r"^([ +-])(\d+)\|(.*)$", re.DOTALL)


@dataclass(frozen=True)
class NumberedGroup:
    """One run of consecutive lines from an omp diff, as unified-diff body lines."""

    old_start: int
    """1-based first old line; for a pure insertion, the old line it follows."""
    new_start: int
    lines: tuple[str, ...]


def numbered_groups(diff: str) -> list[NumberedGroup]:
    """omp's edit diff: ` N|` (context) and `-N|` lines carry old line numbers, `+N|` lines
    new ones. Groups are split wherever the old numbering jumps or a line is not numbered
    (omp separates hunks with an empty line); groups of context alone are dropped.
    """
    groups: list[list[tuple[str, int, str]]] = []
    current: list[tuple[str, int, str]] | None = None
    next_old: int | None = None
    for raw in diff.split("\n"):
        match = _NUMBERED.match(raw)
        if match is None:
            current = None
            continue
        sign, number, text = match[1], int(match[2]), match[3]
        if sign != "+" and current is not None and next_old is not None and number != next_old:
            current = None
        if current is None:
            current, next_old = [], None
            groups.append(current)
        current.append((sign, number, text))
        if sign != "+":
            next_old = number + 1
    out: list[NumberedGroup] = []
    delta = 0  # lines added minus removed by earlier groups
    for group in groups:
        if all(sign == " " for sign, _, _ in group):
            continue
        first_old = next((n for sign, n, _ in group if sign != "+"), None)
        first_new = next((n for sign, n, _ in group if sign == "+"), 0)
        if first_old is not None:
            old_start, new_start = first_old, first_old + delta
        else:  # a pure insertion: place it by its new line number
            old_start, new_start = first_new - delta - 1, first_new
        out.append(NumberedGroup(old_start, new_start, tuple(s + t for s, _, t in group)))
        delta += sum(sign == "+" for sign, _, _ in group) - sum(sign == "-" for sign, _, _ in group)
    return out


def hunks_from_numbered(diff: str) -> list[Hunk]:
    out = []
    for group in numbered_groups(diff):
        old, new, _, _ = _split_lines(list(group.lines))
        out.append(Hunk(group.old_start, tuple(old), tuple(new)))
    return out


type LineOp = tuple[int, int, tuple[str, ...]]
"""omp's ledger edit: (0-based line in the old text, lines removed there, lines inserted)."""


_EOL = re.compile(r"\r\n|\r|\n")
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def as_saved(text: str) -> str:
    """Text as an editor saves it: half of a surrogate pair (an emoji cut by a streamed
    edit) becomes U+FFFD, as UTF-8 cannot hold it. One UTF-16 unit either way."""
    return _LONE_SURROGATE.sub("\ufffd", text)


def _utf16_units(text: str) -> str:
    """The text as UTF-16 code units, one per character (how editors index strings)."""
    units = array("H")
    units.frombytes(text.encode("utf-16-le", "surrogatepass"))
    return "".join(map(chr, units))


def _from_units(units: str) -> str:
    return array("H", map(ord, units)).tobytes().decode("utf-16-le", "surrogatepass")


def apply_range_edits(text: str, edits: list[dict[str, Any]]) -> str:
    """Applies editor edits made against the same text, as VS Code does: each edit has a
    `range` (1-based `startLineNumber`/`startColumn`/`endLineNumber`/`endColumn`, UTF-16
    columns clamped to the line) and new `text`; edits at the same place keep their order."""
    units = _utf16_units(text)
    starts, ends, pos = [], [], 0
    for m in _EOL.finditer(units):
        starts.append(pos)
        ends.append(m.start())
        pos = m.end()
    starts.append(pos)
    ends.append(len(units))

    def offset(line: int, column: int) -> int:
        if line < 1:
            return 0
        if line > len(starts):
            return len(units)
        return min(starts[line - 1] + max(column, 1) - 1, ends[line - 1])

    spans = []
    for n, edit in enumerate(edits):
        r = edit["range"]
        start = offset(r["startLineNumber"], r["startColumn"])
        end = offset(r["endLineNumber"], r["endColumn"])
        spans.append((start, end, n, _utf16_units(edit.get("text") or "")))
    for start, end, _, new in sorted(spans, reverse=True):
        units = units[:start] + new + units[end:]
    return _from_units(units)


@dataclass(frozen=True)
class PatchChunk:
    """One `@@` chunk of the `*** Begin Patch` format (Codex's apply_patch): an optional
    anchor line, the old lines it replaces (context and removed) and the new lines."""

    context: str | None
    old: tuple[str, ...]
    new: tuple[str, ...]
    end_of_file: bool = False


_PUNCTUATION = str.maketrans(
    {
        **dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-"),
        **dict.fromkeys("\u2018\u2019\u201a\u201b", "'"),
        **dict.fromkeys("\u201c\u201d\u201e\u201f", '"'),
        **dict.fromkeys(
            "\u00a0\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u205f\u3000", " "
        ),
    }
)


def _seek(lines: list[str], pattern: tuple[str, ...], start: int, end_of_file: bool) -> int | None:
    """Codex's seek_sequence: the first match at or after `start` (at the end for an
    end-of-file chunk), exact, then ignoring trailing, then surrounding whitespace, then
    typographic punctuation."""
    if not pattern:
        return start
    if len(pattern) > len(lines):
        return None
    first = len(lines) - len(pattern) if end_of_file else start
    for norm in (
        lambda s: s,
        str.rstrip,
        str.strip,
        lambda s: s.strip().translate(_PUNCTUATION),
    ):
        wanted = [norm(p) for p in pattern]
        for i in range(first, len(lines) - len(pattern) + 1):
            if all(norm(lines[i + k]) == w for k, w in enumerate(wanted)):
                return i
    return None


def apply_chunks(text: str | None, chunks: list[PatchChunk]) -> str:
    """Applies `*** Update File` chunks as Codex's apply_patch does (file_update.rs): a
    cursor moves through the file in chunk order, an anchor line is found first, a chunk
    without old lines is appended at the end, and the result ends with a newline."""
    lines = (text or "").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    replacements: list[tuple[int, int, tuple[str, ...]]] = []
    cursor = 0
    for chunk in chunks:
        if chunk.context is not None:
            found = _seek(lines, (chunk.context,), cursor, False)
            if found is None:
                raise PatchError(f"the anchor line {chunk.context!r} is not in the file")
            cursor = found + 1
        if not chunk.old:
            replacements.append((len(lines), 0, chunk.new))
            continue
        old, new = chunk.old, chunk.new
        at = _seek(lines, old, cursor, chunk.end_of_file)
        if at is None and old[-1] == "":
            old = old[:-1]
            new = new[:-1] if new and new[-1] == "" else new
            at = _seek(lines, old, cursor, chunk.end_of_file)
        if at is None:
            raise PatchError("the patched lines are not in the file")
        replacements.append((at, len(old), new))
        cursor = at + len(old)
    for at, count, new in sorted(replacements, reverse=True):
        lines[at : at + count] = new
    if not lines or lines[-1] != "":
        lines.append("")
    return "\n".join(lines)


@dataclass(frozen=True)
class Replacement:
    """An edit tool's exact replacement: `old` must occur once in the file (or, with
    `all`, at least once). An empty `old` in an empty or missing file writes `new`."""

    old: str
    new: str
    all: bool = False


def apply_replacements(text: str | None, replacements: list[Replacement]) -> str:
    out = text or ""
    for r in replacements:
        if not r.old:
            if out:
                raise PatchError("an insertion without anchor text needs an empty file")
            out = r.new
            continue
        found = out.count(r.old)
        if found == 0:
            raise PatchError("the replaced text is not in the file")
        if found > 1 and not r.all:
            raise PatchError(f"the replaced text occurs {found} times, so its place is unclear")
        out = out.replace(r.old, r.new) if r.all else out.replace(r.old, r.new, 1)
    return out


def apply_line_ops(text: str, ops: list[LineOp]) -> str:
    """Applies positional line edits. They carry no removed text, so they cannot be checked
    here; omp's ledger fingerprints the result instead."""
    lines = text.split("\n")
    for at, removed, inserted in sorted(ops, key=lambda op: op[0], reverse=True):
        if not 0 <= at <= len(lines) or at + removed > len(lines):
            raise PatchError(f"line edit at {at + 1} is outside the file")
        lines[at : at + removed] = inserted
    return "\n".join(lines)


def _hunk(start: int, body: list[str]) -> Hunk:
    # A diff's final "" (after the last newline) is not a context line.
    while body and body[-1] == " ":
        body.pop()
    old, new, old_nl, new_nl = _split_lines(body)
    return Hunk(start, tuple(old), tuple(new), old_nl, new_nl)


def _split_lines(lines: list[str]) -> tuple[list[str], list[str], bool, bool]:
    old: list[str] = []
    new: list[str] = []
    old_nl = new_nl = False
    last = ""
    for line in lines:
        tag, text = line[:1], line[1:]
        if line.startswith("\\"):  # "\ No newline at end of file" applies to the previous line
            if last in (" ", "-"):
                old_nl = True
            if last in (" ", "+"):
                new_nl = True
            continue
        if tag == " ":
            old.append(text)
            new.append(text)
        elif tag == "-":
            old.append(text)
        elif tag == "+":
            new.append(text)
        else:
            raise PatchError(f"unexpected diff line {line[:40]!r}")
        last = tag
    return old, new, old_nl, new_nl


@dataclass(frozen=True)
class Applied:
    text: str
    max_offset: int
    """Largest distance a hunk had to move from its stated position (0 = clean)."""


def apply(text: str, hunks: list[Hunk]) -> Applied:
    doc = Text.parse(text)
    was_empty = not doc.lines
    eof_marked = False  # a "\ No newline at end of file" marker decided the ending
    shift = 0  # line-count change from earlier hunks
    max_offset = 0
    for hunk in hunks:
        expected = max(hunk.old_start - 1, 0) + shift if hunk.old else hunk.old_start + shift
        at = _locate(doc.lines, hunk.old, expected)
        if at is None:
            raise PatchError(f"hunk at line {hunk.old_start} does not match the file")
        max_offset = max(max_offset, abs(at - expected))
        doc.lines[at : at + len(hunk.old)] = hunk.new
        shift += len(hunk.new) - len(hunk.old)
        ends_file = at + len(hunk.new) >= len(doc.lines)
        if ends_file and (hunk.old_no_newline or hunk.new_no_newline):
            doc.trailing_newline = not hunk.new_no_newline
            eof_marked = True
    if was_empty and doc.lines and not eof_marked:
        doc.trailing_newline = True  # a new file gets a final newline unless marked otherwise
    return Applied(doc.render(), max_offset)


def _locate(lines: list[str], block: tuple[str, ...], expected: int) -> int | None:
    if not block:
        return min(max(expected, 0), len(lines))
    n = len(block)
    for distance in range(MAX_OFFSET + 1):
        for at in (expected - distance, expected + distance) if distance else (expected,):
            if 0 <= at <= len(lines) - n and tuple(lines[at : at + n]) == block:
                return at
    return None
