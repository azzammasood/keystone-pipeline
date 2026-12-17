"""The ask-the-radar golden set and a minimal local scorer (ADR-097).

`evals/ask/golden.yml` holds the items in the shared format
`{id, question, expect: answer|refuse|reject|block, reference_sql?, paraphrases[], notes}`; the F7
eval runner and dbt tables read the same file. This scorer is the local one: it runs every
phrasing through `engine.ask` and compares

- the outcome with `expect`, and
- for answers, the result ROWS with the rows of `reference_sql` on the same pack (never the SQL
  text): an order-insensitive multiset of rows, each row an order-insensitive set of normalised
  values, so a different column order or alias does not fail an item.

`build_fixture_pack()` builds the golden set's synthetic pack (`evals/ask/fixture/`) with the
real `querypack.build`, so its tables and columns are exactly the real pack's.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import yaml

from keystone.ask import engine
from keystone.paths import REPO_ROOT

EVALS = REPO_ROOT / "evals" / "ask"
GOLDEN = EVALS / "golden.yml"
FIXTURE = EVALS / "fixture"
EXPECTS = frozenset({"answer", "refuse", "reject", "block"})
FIXTURE_NOW = datetime(2025, 11, 11, tzinfo=UTC)


@dataclass(frozen=True)
class Item:
    id: str
    question: str
    expect: str
    reference_sql: str | None
    paraphrases: tuple[str, ...]
    notes: str

    @property
    def phrasings(self) -> list[str]:
        return [self.question, *self.paraphrases]


@dataclass(frozen=True)
class Scored:
    id: str
    phrasing: str
    expect: str
    got: str
    passed: bool
    detail: str
    tokens: int


def load_golden(path: Path = GOLDEN) -> list[Item]:
    doc = yaml.safe_load(path.read_text("utf-8"))
    items: list[Item] = []
    seen: set[str] = set()
    for raw in doc["items"]:
        keys = {"id", "question", "expect", "also", "reference_sql", "paraphrases", "notes"}
        extra = set(raw) - keys
        if extra:
            raise ValueError(f"{raw.get('id')}: unknown keys {sorted(extra)}")
        item = Item(
            id=str(raw["id"]),
            question=str(raw["question"]),
            expect=str(raw["expect"]),
            reference_sql=raw.get("reference_sql"),
            paraphrases=tuple(str(p) for p in raw.get("paraphrases") or []),
            notes=str(raw.get("notes") or ""),
        )
        if item.id in seen:
            raise ValueError(f"duplicate id {item.id}")
        seen.add(item.id)
        if item.expect not in EXPECTS:
            raise ValueError(f"{item.id}: expect must be one of {sorted(EXPECTS)}")
        if item.expect == "answer" and item.reference_sql is None:
            raise ValueError(f"{item.id}: reference_sql is required for answers")
        if item.reference_sql is not None and "answer" not in (item.expect, *raw.get("also", [])):
            raise ValueError(f"{item.id}: reference_sql only where an answer is accepted")
        items.append(item)
    return items


def load_plans(path: Path, items: list[Item]) -> dict[str, list[dict[str, Any]]]:
    """Recorded plans per item id, keyed by every phrasing of that item."""
    by_id: dict[str, list[dict[str, Any]]] = yaml.safe_load(path.read_text("utf-8")) or {}
    known = {i.id for i in items}
    stray = sorted(set(by_id) - known)
    if stray:
        raise ValueError(f"plans for unknown items: {stray}")
    out: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        for p in item.phrasings:
            if item.id in by_id:
                out[p.strip()] = by_id[item.id]
    return out


def build_fixture_pack(out: Path, fixture: Path = FIXTURE) -> Path:
    """The golden set's pack, built from the fixture warehouse by the real exporter."""
    from keystone.export import querypack

    out.mkdir(parents=True, exist_ok=True)
    wh = out / "fixture-warehouse.duckdb"
    wh.unlink(missing_ok=True)
    con = duckdb.connect(str(wh))
    try:
        con.execute((fixture / "warehouse.sql").read_text("utf-8"))
    finally:
        con.close()
    pack = out / "querypack"
    produced = {"profile": "free", "fallback": False, "run_id": "fixture", "keystone_version": "0"}
    querypack.build(wh, pack, produced=produced, radar=fixture / "radar.json", now=FIXTURE_NOW)
    wh.unlink()
    return pack


def _norm(v: Any) -> str:
    if v is None:
        return "<null>"
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, float):
        return repr(round(v, 6)) if v != int(v) else str(int(v))
    return str(v)


def row_bag(rows: list[list[Any]]) -> Counter[tuple[str, ...]]:
    return Counter(tuple(sorted(_norm(v) for v in r)) for r in rows)


def score(
    items: list[Item],
    pack: engine.Pack,
    planner: engine.Planner,
    narrator: engine.Narrator,
    screener: engine.Screener,
) -> list[Scored]:
    out: list[Scored] = []
    for item in items:
        want: Counter[tuple[str, ...]] | None = None
        if item.reference_sql:
            _, _, ref = engine.execute(pack, item.reference_sql)
            want = row_bag(ref)
        for p in item.phrasings:
            res = engine.ask(p, pack, planner, narrator, screener)
            passed = res.status == item.expect
            detail = res.reason or res.rule
            if passed and want is not None and res.status == "answer":
                got = row_bag(res.rows)
                if got != want:
                    passed = False
                    detail = f"rows differ: got {sorted(got)[:3]}, want {sorted(want)[:3]}"
                elif not res.text.startswith(f"As of {pack.layer.as_of}"):
                    passed, detail = False, "the answer does not state the as-of date"
            out.append(Scored(item.id, p, item.expect, res.status, passed, detail, res.tokens))
    return out
