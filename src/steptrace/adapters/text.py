"""Small text helpers shared by the adapters."""

import json
import os
from typing import Any

from steptrace.patching import numbered_groups

SUMMARY_LEN = 200
RAW_STRING_LIMIT = 20_000


def one_line(text: str, limit: int = SUMMARY_LEN) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def count_diff_lines(diff: str) -> tuple[int, int]:
    """Added and removed lines in a unified diff, ignoring file headers."""
    added = removed = 0
    for line in diff.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return added, removed


def count_lines(text: str) -> int:
    return len(text.splitlines())


def display_path(path: str, cwd: str | None) -> str:
    """`path` relative to the session's directory when inside it, for diff headers.

    Keeps headers short and leaves the user's home directory out of shared output.
    """
    if cwd:
        root = cwd.rstrip("/\\")
        if path.startswith((root + "/", root + "\\")):
            return path[len(root) + 1 :]
        # The same folder written with other separators (`C:/proj` against `C:\proj`).
        root, normal = os.path.normpath(root), os.path.normpath(path)
        if normal.startswith(root + os.sep):
            return normal[len(root) + 1 :]
    return path


def hunks_to_diff(path: str, hunks: list[dict[str, Any]]) -> str:
    """Renders Claude Code's structuredPatch hunks as a unified diff."""
    out = [f"--- a/{path.lstrip('/')}", f"+++ b/{path.lstrip('/')}"]
    for h in hunks:
        out.append(
            f"@@ -{h.get('oldStart', 0)},{h.get('oldLines', 0)}"
            f" +{h.get('newStart', 0)},{h.get('newLines', 0)} @@"
        )
        out.extend(h.get("lines", []))
    return "\n".join(out) + "\n"


def numbered_to_diff(path: str, diff: str) -> str:
    """Renders omp's line-numbered edit diff as a unified diff."""
    out = [f"--- a/{path.lstrip('/')}", f"+++ b/{path.lstrip('/')}"]
    for group in numbered_groups(diff):
        old = sum(not line.startswith("+") for line in group.lines)
        new = sum(not line.startswith("-") for line in group.lines)
        out.append(f"@@ -{group.old_start},{old} +{group.new_start},{new} @@")
        out.extend(group.lines)
    return "\n".join(out) + "\n"


def content_to_diff(path: str, content: str, *, added: bool) -> str:
    lines = content.splitlines()
    sign = "+" if added else "-"
    header = (
        ["--- /dev/null", f"+++ b/{path.lstrip('/')}", f"@@ -0,0 +1,{len(lines)} @@"]
        if added
        else [f"--- a/{path.lstrip('/')}", "+++ /dev/null", f"@@ -1,{len(lines)} +0,0 @@"]
    )
    return "\n".join(header + [sign + line for line in lines]) + "\n"


def truncate_strings(value: Any, limit: int = RAW_STRING_LIMIT) -> Any:
    """Caps long strings (file contents, images) so raw entries stay viewable."""
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + f"… [{len(value) - limit} more characters]"
    if isinstance(value, dict):
        return {k: truncate_strings(v, limit) for k, v in value.items()}
    if isinstance(value, list):
        return [truncate_strings(v, limit) for v in value]
    return value


def summarize_input(value: Any, keys: tuple[str, ...]) -> str:
    """The first present key's value, else compact JSON of the whole input."""
    if isinstance(value, dict):
        for key in keys:
            if isinstance(value.get(key), str) and value[key]:
                return one_line(value[key])
    if isinstance(value, str):
        return one_line(value)
    return one_line(json.dumps(value, ensure_ascii=False))
