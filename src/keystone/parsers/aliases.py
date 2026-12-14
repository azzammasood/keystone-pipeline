"""Accepted field aliases the parser reads (`config/drift_aliases.yml`, F6, ADR-100).

An alias says: in era E, for events of type T (or `_envelope` for every type), when the read
path `read` is absent and `source` is present, read `source` instead. It fills an absent key
only, never overwrites one, so an hour that still has the old field parses exactly as before.
Aliases arrive only through a reviewed change (`keystone parse triage-drift --branch`) after
the no-regression gate (`parsers/triage.py`); the file is empty until one is accepted.
"""

from collections.abc import Sequence
from functools import cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, field_validator

from keystone.parsers.drift import ENVELOPE
from keystone.parsers.read_paths import READ_PATHS
from keystone.paths import CONFIG_DIR

ALIASES_PATH = CONFIG_DIR / "drift_aliases.yml"
HEADER = (
    "# Field aliases the GH Archive parser reads (src/keystone/parsers/aliases.py, ADR-100).\n"
    "# Each one fills an absent read path from a renamed or moved source path, for one era and\n"
    "# event type (`_envelope`: every type). Added only by a reviewed change that passed the\n"
    "# no-regression gate of `keystone parse triage-drift`. Paths and names only, no values.\n"
)


class Alias(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    era: str
    scope: str  # event type, or _envelope
    read: str  # a path in READ_PATHS
    source: str  # the path the value now lives at
    adr: str = ""

    @field_validator("read")
    @classmethod
    def _read_path(cls, v: str) -> str:
        if v not in READ_PATHS:
            raise ValueError(f"{v!r} is not a path the parser reads (parsers/read_paths.py)")
        return v

    @field_validator("source")
    @classmethod
    def _plain_path(cls, v: str) -> str:
        if not v or "[]" in v or any(not part for part in v.split(".")):
            raise ValueError(f"{v!r} is not a plain dotted key path")
        return v

    def applies(self, era: str, event_type: Any) -> bool:
        return self.era == era and self.scope in (ENVELOPE, event_type)


def load_aliases(path: Path = ALIASES_PATH) -> tuple[Alias, ...]:
    if not path.exists():
        return ()
    data = yaml.safe_load(path.read_text("utf-8")) or {}
    return tuple(Alias.model_validate(a) for a in data.get("aliases") or [])


@cache
def default_aliases() -> tuple[Alias, ...]:
    return load_aliases()


def save_aliases(aliases: Sequence[Alias], path: Path = ALIASES_PATH) -> None:
    rows = [a.model_dump() for a in sorted(set(aliases), key=lambda a: (a.era, a.scope, a.read))]
    body = yaml.safe_dump({"aliases": rows}, sort_keys=False, width=100)
    path.write_text(HEADER + body, encoding="utf-8")


_MISSING = object()


def lookup(rec: dict[str, Any], path: str) -> Any:
    """The value at a dotted path, or `_MISSING` when any key on the way is absent."""
    node: Any = rec
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return _MISSING
        node = node[part]
    return node


def present(rec: dict[str, Any], path: str) -> bool:
    return lookup(rec, path) is not _MISSING


def apply_aliases(rec: dict[str, Any], aliases: Sequence[Alias], era: str) -> dict[str, Any]:
    """The record with each applicable alias filled in; unchanged (same object) when none
    applies. Dicts on the way are copied, so the caller's record is never modified."""
    etype = rec.get("type")
    out = rec
    for a in aliases:
        if not a.applies(era, etype) or present(out, a.read):
            continue
        value = lookup(out, a.source)
        if value is _MISSING:
            continue
        out = _set(out, a.read.split("."), value) or out
    return out


def _set(node: dict[str, Any], parts: list[str], value: Any) -> dict[str, Any] | None:
    """A copy with the value set, or None when a key on the way holds a non-dict (the E0
    integer `payload.issue`, say): an alias never replaces a value of another shape."""
    copy = dict(node)
    if len(parts) == 1:
        copy[parts[0]] = value
        return copy
    child = copy.get(parts[0], {})
    if not isinstance(child, dict):
        return None
    inner = _set(child, parts[1:], value)
    if inner is None:
        return None
    copy[parts[0]] = inner
    return copy
