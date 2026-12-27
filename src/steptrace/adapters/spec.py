"""Declarative adapter specs and drift tracking (self-healing layers 1, 2 and 5).

A spec lists the entry types and fields each agent version is known to write, the field
paths the adapter reads (with fallbacks, so a renamed field is fixed by editing the spec,
not the code) and how tools are classified. Anything outside the spec is recorded as drift
instead of failing the parse.
"""

import re
import tomllib
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from functools import cache
from importlib.resources import files
from typing import Any

from steptrace.model import Diagnostics, SideEffects

_MISSING = object()


def _parse_version(text: str) -> tuple[int, ...] | None:
    match = re.match(r"(\d+(?:\.\d+)*)", text)
    return tuple(int(p) for p in match.group(1).split(".")) if match else None


@dataclass(frozen=True)
class AdapterSpec:
    name: str
    tested_min: str
    tested_max: str
    known_entry_types: frozenset[str]
    known_fields: dict[str, frozenset[str]]
    paths: dict[str, tuple[str, ...]]
    tool_classes: dict[str, SideEffects]
    error_prefixes: tuple[str, ...] = ()
    exit_codes: tuple[re.Pattern[str], ...] = ()
    """Where a command's exit code stands in its output, when the log has no status."""
    unversioned: bool = False
    """The agent does not record its version; drift in entry types and fields still shows."""

    def version_tested(self, version: str | None) -> bool:
        if version is None and self.unversioned:
            return True
        parsed = _parse_version(version) if version else None
        low, high = _parse_version(self.tested_min), _parse_version(self.tested_max)
        if parsed is None or low is None or high is None:
            return False
        # Compare on the tested precision so 2.1.400 counts as 2.1.x when max is "2.1".
        return low <= parsed[: len(low)] and parsed[: len(high)] <= high

    def command_failed(self, output: str) -> bool:
        """Whether a command (or one of several in a tool call) exited with an error."""
        return any(int(m.group(1)) != 0 for p in self.exit_codes for m in p.finditer(output))

    def classify_tool(self, name: str) -> SideEffects:
        if name in self.tool_classes:
            return self.tool_classes[name]
        for pattern, cls in self.tool_classes.items():
            if pattern.endswith("*") and name.startswith(pattern[:-1]):
                return cls
        return "unknown"


@cache
def load_spec(name: str) -> AdapterSpec:
    spec = files("steptrace.adapters.specs").joinpath(f"{name}.toml")
    raw = tomllib.loads(spec.read_text(encoding="utf-8"))
    tool_classes: dict[str, SideEffects] = {}
    for cls, tools in raw["tools"].items():
        for tool in tools:
            tool_classes[tool] = cls
    return AdapterSpec(
        name=name,
        tested_min=raw["tested"]["min"],
        tested_max=raw["tested"]["max"],
        known_entry_types=frozenset(raw["entry_types"]["known"]),
        known_fields={k: frozenset(v) for k, v in raw["known_fields"].items()},
        paths={k: tuple(v) for k, v in raw["paths"].items()},
        tool_classes=tool_classes,
        error_prefixes=tuple(raw.get("errors", {}).get("output_prefixes", [])),
        exit_codes=tuple(
            re.compile(p, re.MULTILINE) for p in raw.get("errors", {}).get("exit_codes", [])
        ),
        unversioned=bool(raw["tested"].get("unversioned", False)),
    )


def _dig(obj: Any, dotted: str) -> Any:
    for part in dotted.split("."):
        if not isinstance(obj, dict) or part not in obj:
            return _MISSING
        obj = obj[part]
    return obj


@dataclass
class DriftTracker:
    """Collects layer-2 drift while an adapter parses one session."""

    spec: AdapterSpec
    unknown_types: Counter[str] = field(default_factory=Counter)
    unknown_fields: defaultdict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    missing: Counter[str] = field(default_factory=Counter)
    unparsable: int = 0
    warnings: list[str] = field(default_factory=list)

    def get(self, obj: Any, key: str, default: Any = None, *, required: bool = False) -> Any:
        """Reads a spec path, trying each fallback in order; null counts as absent."""
        for path in self.spec.paths[key]:
            value = _dig(obj, path)
            if value is not _MISSING and value is not None:
                return value
        if required:
            self.missing[key] += 1
        return default

    def observe(self, kind: str, obj: dict[str, Any]) -> bool:
        """Records unknown entry types and fields; returns whether the type is known."""
        if kind not in self.spec.known_entry_types:
            self.unknown_types[kind] += 1
            return False
        known = self.spec.known_fields.get(kind)
        if known is not None:
            extra = obj.keys() - known
            if extra:
                self.unknown_fields[kind].update(extra)
        return True

    def diagnostics(self, version: str | None, abandoned: int = 0) -> Diagnostics:
        tested = self.spec.version_tested(version)
        warnings = list(self.warnings)
        if not tested:
            warnings.append(
                f"{self.spec.name} {version or '(unknown version)'} is outside the tested range "
                f"{self.spec.tested_min} to {self.spec.tested_max}; results may be incomplete."
            )
        if self.missing:
            fields_ = ", ".join(f"{k} ({n} times)" for k, n in self.missing.most_common())
            warnings.append(f"Expected fields were missing: {fields_}.")
        return Diagnostics(
            adapter_spec=self.spec.name,
            version=version,
            version_tested=tested,
            unknown_entry_types=dict(self.unknown_types),
            unknown_fields={k: sorted(v) for k, v in sorted(self.unknown_fields.items())},
            missing_fields=dict(self.missing),
            unparsable_lines=self.unparsable,
            abandoned_entries=abandoned,
            warnings=warnings,
        )
