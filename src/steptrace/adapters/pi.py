"""Pi adapter: ~/.pi/agent/sessions/--<path>--/<time>_<session>.jsonl.

omp is a fork of Pi and keeps its log format: a `session` header, then entries that form a
tree through `parentId`, with tool calls as `toolCall` blocks joined to `toolResult`
messages by `toolCallId`. So this adapter is omp's, minus what omp added (the change
ledger, subagents, title entries) and with Pi's edit result:

- `edit` takes `path` and `edits` (older versions: `oldText`/`newText`); its result
  `details.diff` is a display diff with line numbers (`+ 12 text`, `- 12 text`,
  `  12 text`, and `   ...` between hunks), the same numbering as omp's `+12|text`.
  Newer versions also log a unified `details.patch`; the display diff is in every version.
- `write` logs the content it wrote, in its arguments.

Pi does not log its own version; the header's `version` is the log format (3 since 2025).
"""

import re

from steptrace.adapters.omp import OmpAdapter
from steptrace.model import Agent

_DISPLAY_LINE = re.compile(r"^([ +-]) *(\d+) (.*)$", re.DOTALL)


class PiAdapter(OmpAdapter):
    agent: Agent = "pi"
    spec_name = "pi"

    @staticmethod
    def _numbered(diff: str) -> str:
        """Pi's display diff (`+ 12 text`) in omp's line-numbered form (`+12|text`). Lines
        without a number (the `...` between hunks) stay as they are and split hunks."""
        out = []
        for line in diff.split("\n"):
            match = _DISPLAY_LINE.match(line)
            out.append(f"{match[1]}{match[2]}|{match[3]}" if match else line)
        return "\n".join(out)
