"""The semantic layer of ask-the-radar, generated (ADR-097).

Tables and columns come from the query pack (`querypack.json` when a pack is given, else the
SELECTs in `keystone.export.querypack.TABLES`, read by sqlglot), descriptions from
`metadata/catalog.json` (each table's `source` dataset in `config/ask.yml`), glossary terms from
`metadata/glossary.json`, notes and derived-column descriptions from `config/ask.yml`. Columns
marked `values: auto` list their distinct values, read from the pack when the layer is built.

`disagreements()` is the CI check (`keystone ask-check`): every pack table and column must be
described, and config/ask.yml may name only tables and columns that the pack has.
"""

import json
import re
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

import duckdb
import sqlglot
import yaml

from keystone.paths import CONFIG_DIR, REPO_ROOT

ASK_YML = CONFIG_DIR / "ask.yml"
CATALOG = REPO_ROOT / "metadata" / "catalog.json"
GLOSSARY = REPO_ROOT / "metadata" / "glossary.json"


@dataclass(frozen=True)
class Absent:
    pattern: str
    what: str


@dataclass
class Column:
    name: str
    type: str
    description: str
    values: list[str] | None = None
    terms: list[str] = field(default_factory=list)


@dataclass
class Table:
    name: str
    description: str
    grain: str
    notes: str
    columns: dict[str, Column]


@dataclass
class Layer:
    tables: dict[str, Table]
    as_of: str | None
    limitations: list[str]
    row_cap: int
    era_break: str
    absent: list[Absent]

    def columns_of(self, table: str) -> set[str]:
        return set(self.tables[table].columns)

    def for_model(self) -> dict[str, Any]:
        """The layer as the planner sees it (passed as quoted JSON data)."""
        return {
            "as_of": self.as_of,
            "era_break": self.era_break,
            "row_cap": self.row_cap,
            "limitations": self.limitations,
            "tables": {
                t.name: {
                    "description": t.description,
                    "grain": t.grain,
                    "notes": t.notes,
                    "columns": {
                        c.name: {
                            "type": c.type,
                            "description": c.description,
                            **({"values": c.values} if c.values is not None else {}),
                            **({"terms": c.terms} if c.terms else {}),
                        }
                        for c in t.columns.values()
                    },
                }
                for t in self.tables.values()
            },
        }


@cache
def config() -> dict[str, Any]:
    got: dict[str, Any] = yaml.safe_load(ASK_YML.read_text("utf-8"))
    return got


def _catalog() -> dict[str, dict[str, Any]]:
    doc = json.loads(CATALOG.read_text("utf-8"))
    return {d["id"]: d for d in doc["datasets"]}


def _glossary() -> list[dict[str, Any]]:
    got: list[dict[str, Any]] = json.loads(GLOSSARY.read_text("utf-8"))["terms"]
    return got


def static_tables() -> dict[str, list[str]]:
    """Pack tables and their columns as `querypack.TABLES` writes them (no pack needed)."""
    from keystone.export import querypack

    out: dict[str, list[str]] = {}
    for t in querypack.TABLES:
        tree = sqlglot.parse_one(t.sql, read="duckdb")
        assert isinstance(tree, sqlglot.exp.Query)
        out[t.name] = list(tree.named_selects)
    return out


def read_manifest(pack: Path) -> dict[str, Any]:
    got: dict[str, Any] = json.loads((pack / "querypack.json").read_text("utf-8"))
    return got


def disagreements(manifest: dict[str, Any] | None = None) -> list[str]:
    """Empty when config/ask.yml, the catalog and the pack agree; else one line per problem."""
    cfg = config()
    catalog = _catalog()
    problems: list[str] = []
    static = static_tables()
    pack: dict[str, list[str]] = dict(static)
    if manifest is not None:
        pack = {r["table"]: [c["name"] for c in r["columns"]] for r in manifest["rows"]}
        for name, cols in static.items():
            if name in pack and pack[name] != cols:
                problems.append(f"{name}: pack columns {pack[name]} differ from querypack {cols}")
    tables: dict[str, Any] = cfg["tables"]
    for name in sorted(set(static) - set(tables)):
        problems.append(f"{name}: a pack table missing from config/ask.yml")
    for name in sorted(set(pack) - set(tables)):
        if name not in static:
            problems.append(f"{name}: a pack table missing from config/ask.yml")
    for name, spec in tables.items():
        overrides: dict[str, Any] = spec.get("columns") or {}
        if name not in pack:
            if not spec.get("optional"):
                problems.append(f"{name}: in config/ask.yml but not in the pack")
            else:
                # an optional table not in this pack: its config must still describe itself
                for col, o in overrides.items():
                    if not (o or {}).get("description"):
                        problems.append(f"{name}.{col}: optional table column has no description")
            continue
        source = spec.get("source")
        described: dict[str, str] = {}
        if source is not None:
            if source not in catalog:
                problems.append(f"{name}: source {source} is not in metadata/catalog.json")
            else:
                described = {c["name"]: c["description"] for c in catalog[source]["columns"]}
        for col in overrides:
            if col not in pack[name]:
                problems.append(f"{name}.{col}: in config/ask.yml but not a pack column")
        for col in pack[name]:
            if not ((overrides.get(col) or {}).get("description") or described.get(col)):
                problems.append(f"{name}.{col}: no description (catalog or config/ask.yml)")
    for a in cfg.get("absent") or []:
        try:
            re.compile(a["pattern"])
        except re.error as exc:
            problems.append(f"absent pattern {a['pattern']!r}: {exc}")
    return problems


def _terms_for(source: str | None, column: str) -> list[str]:
    if source is None:
        return []
    ref = f"{source}#{column}"
    return [t["term"] for t in _glossary() if ref in t.get("attached_to", [])]


def _absent(columns: set[str]) -> list[Absent]:
    cfg = config()
    out = [Absent(a["pattern"], a["what"]) for a in cfg.get("absent") or []]
    for t in _glossary():
        name = t["term"]
        if not str(t.get("status", "")).startswith("planned"):
            continue
        if name.replace(" ", "_") in columns:
            continue  # the pack holds it (e.g. fragility in the radar)
        words = r"[\s_-]+".join(re.escape(w) for w in name.split())
        out.append(Absent(rf"\b{words}\b", f"{name} ({t['status']})"))
    return out


def build(pack: Path, con: duckdb.DuckDBPyConnection | None = None) -> Layer:
    """The layer for one pack. `con` (tables loaded) lets `values: auto` read the data."""
    cfg = config()
    catalog = _catalog()
    manifest = read_manifest(pack)
    tables: dict[str, Table] = {}
    every_column: set[str] = set()
    for row in manifest["rows"]:
        name = row["table"]
        spec = cfg["tables"].get(name)
        if spec is None:
            continue  # a table the layer does not know is not offered (ask-check flags it)
        source = spec.get("source")
        described = (
            {c["name"]: c["description"] for c in catalog[source]["columns"]}
            if source in catalog
            else {}
        )
        overrides: dict[str, Any] = spec.get("columns") or {}
        cols: dict[str, Column] = {}
        for c in row["columns"]:
            o = overrides.get(c["name"]) or {}
            col = Column(
                c["name"],
                c["type"],
                o.get("description") or described.get(c["name"], ""),
                terms=_terms_for(source, c["name"]),
            )
            if o.get("values") == "auto" and con is not None:
                col.values = _values(con, name, c["name"], int(cfg["values_max"]))
            cols[c["name"]] = col
            every_column.add(c["name"])
        tables[name] = Table(name, row["description"], row["grain"], spec.get("notes", ""), cols)
    end = (manifest.get("window") or {}).get("end")
    return Layer(
        tables=tables,
        as_of=str(end)[:10] if end else None,
        limitations=list(manifest.get("limitations") or []),
        row_cap=int(cfg["row_cap"]),
        era_break=str(cfg["era_break"]),
        absent=_absent(every_column),
    )


def _values(con: duckdb.DuckDBPyConnection, table: str, column: str, most: int) -> list[str] | None:
    rows = con.execute(
        f'SELECT DISTINCT CAST("{column}" AS VARCHAR) AS v FROM "{table}" '
        f"WHERE v IS NOT NULL ORDER BY v LIMIT {most + 1}"
    ).fetchall()
    if len(rows) > most:
        return None  # high cardinality: not listed
    return [str(r[0]) for r in rows]
