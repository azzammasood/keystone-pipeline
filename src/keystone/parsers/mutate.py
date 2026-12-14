"""Synthetic shape changes to GH Archive records: rename, move, remove, add (F6, ADR-100).

Used by the chaos eval (`evals/drift/`) and by triage to find which parsed columns a read path
feeds (remove it, parse again, compare). Never applied to data that is published.
"""

import gzip
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from keystone import jsonio
from keystone.parsers.aliases import lookup, present
from keystone.parsers.drift import ENVELOPE

Kind = Literal["rename", "move", "remove", "add"]
ADDED_VALUE = "synthetic"  # the value an `add` mutation writes (a new, unread field)


@dataclass(frozen=True)
class Mutation:
    kind: Kind
    scope: str  # event type, or _envelope for every type
    path: str
    to: str = ""  # rename and move: the new path

    def applies(self, rec: dict[str, Any]) -> bool:
        return self.scope in (ENVELOPE, rec.get("type"))


def _delete(node: dict[str, Any], parts: list[str]) -> dict[str, Any]:
    copy = dict(node)
    if len(parts) == 1:
        copy.pop(parts[0], None)
    elif isinstance(copy.get(parts[0]), dict):
        copy[parts[0]] = _delete(copy[parts[0]], parts[1:])
    return copy


def _put(node: dict[str, Any], parts: list[str], value: Any) -> dict[str, Any]:
    copy = dict(node)
    if len(parts) == 1:
        copy[parts[0]] = value
        return copy
    child = copy.get(parts[0])
    copy[parts[0]] = _put(child if isinstance(child, dict) else {}, parts[1:], value)
    return copy


def mutate(rec: dict[str, Any], m: Mutation) -> dict[str, Any]:
    if not m.applies(rec):
        return rec
    if m.kind == "add":
        return _put(rec, m.path.split("."), ADDED_VALUE)
    if not present(rec, m.path):
        return rec
    value = lookup(rec, m.path)
    out = _delete(rec, m.path.split("."))
    if m.kind in ("rename", "move"):
        out = _put(out, m.to.split("."), value)
    return out


def mutate_file(src: Path, dest: Path, mutations: list[Mutation]) -> Path:
    """Write `src` with every mutation applied to each record (key order kept otherwise)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    out: list[bytes] = []
    with gzip.open(src, "rb") as fh:
        for raw in fh:
            line = raw.rstrip(b"\r\n")
            if not line.strip():
                continue
            rec = jsonio.loads(line)
            if isinstance(rec, dict):
                for m in mutations:
                    rec = mutate(rec, m)
            out.append(jsonio.dumps(rec))
    with gzip.GzipFile(dest, "wb", mtime=0) as fh:
        fh.write(b"\n".join(out) + b"\n")
    return dest
