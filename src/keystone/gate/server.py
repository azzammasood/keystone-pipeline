"""`keystone mcp serve`: a stdio MCP server over a local query pack (ADR-095).

Read-only tools return rows plus caveats; there is no model inside (the calling agent is the
model). Resources give the agent Keystone's own words to quote: the semantic notes (generated
from `metadata/glossary.json`, `metadata/catalog.json`, the radar row contract and the pack
manifest, so they cannot drift from the dbt docs) and the pack's limitations and as-of date.
The server runs locally: a scanned lockfile never leaves the machine.
"""

import json
from pathlib import Path
from typing import Any

import duckdb
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from keystone import __version__
from keystone.export.querypack import TABLES
from keystone.gate import lockfiles
from keystone.gate.pack import Pack
from keystone.paths import CONTRACTS_DIR, METADATA_DIR

INSTRUCTIONS = (
    "Keystone: open-source supply-chain signals at repository and package level, read from a "
    "local query pack. Tools return rows and caveats, never a verdict. Say 'signals', never "
    "that a project will be abandoned or is unsafe; quote the caveats and the as-of date; a "
    "package missing from the pack has no signal, which is not a clean bill. Resources: "
    "keystone://semantic (what each table and column means) and keystone://limitations."
)
READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
# Columns the pack adds when it rolls days up to months (querypack._monthly)
_MONTHLY_COLUMNS = {
    "month": "First day of the calendar month (UTC).",
    "active_days": "Days in the month with activity, within this era and completeness period.",
}


def _catalog_columns() -> dict[str, dict[str, str]]:
    path = METADATA_DIR / "catalog.json"
    if not path.exists():
        return {}
    out: dict[str, dict[str, str]] = {}
    for ds in json.loads(path.read_text("utf-8")).get("datasets", []):
        ident = str(ds.get("id", ""))
        if ident.startswith("duckdb://keystone/keystone."):
            model = ident.removeprefix("duckdb://keystone/keystone.")
            out[model] = {
                c["name"]: c.get("description") or "" for c in ds.get("columns", []) if "name" in c
            }
    return out


def semantic_notes(pack: Pack) -> dict[str, Any]:
    """What each pack table and column means, from the generated metadata (not hand-written)."""
    catalog = _catalog_columns()
    models = {t.name: t.model for t in TABLES}
    radar_schema = CONTRACTS_DIR / "radar_row.schema.json"
    radar_cols: dict[str, str] = {}
    if radar_schema.exists():
        props = json.loads(radar_schema.read_text("utf-8")).get("properties", {})
        radar_cols = {k: str(v.get("description", "")) for k, v in props.items()}
    tables = []
    for row in pack.manifest["rows"]:
        source = catalog.get(models.get(row["table"], ""), {})
        if row["table"] == "radar":
            source = radar_cols
        tables.append(
            {
                "table": row["table"],
                "grain": row["grain"],
                "description": row["description"],
                "warehouse_model": models.get(row["table"]),
                "columns": [
                    {
                        "name": c["name"],
                        "type": c["type"],
                        "description": source.get(c["name"]) or _MONTHLY_COLUMNS.get(c["name"]),
                    }
                    for c in row["columns"]
                ],
            }
        )
    glossary_path = METADATA_DIR / "glossary.json"
    glossary = (
        [
            {k: t.get(k) for k in ("term", "definition", "status")}
            for t in json.loads(glossary_path.read_text("utf-8")).get("terms", [])
        ]
        if glossary_path.exists()
        else []
    )
    return {
        "glossary": glossary,
        "tables": tables,
        "derived_in_server": {
            "fragility_percentile": "Share (0-100) of scored repositories in this pack whose "
            "fragility is at or below this one (cume_dist over the radar's scored rows).",
            "open advisory": "An OSV advisory for the package that is not withdrawn.",
            "package key": "ecosystem/name; PyPI names normalised as in PEP 503, NuGet lower "
            "case (the warehouse's canonical_package_key).",
        },
        "as_of": pack.as_of,
    }


def build(pack_dir: Path) -> MCPServer:
    pack = Pack(pack_dir)
    server: MCPServer = MCPServer(name="keystone", version=__version__, instructions=INSTRUCTIONS)

    @server.tool(annotations=READ_ONLY)
    def package_signals(ecosystem: str, name: str) -> dict[str, Any]:
        """Signals for one package (ecosystem as in OSV: PyPI, npm, Go, ...): its repositories,
        advisory counts, the radar's fragility, percentile, risk, top signals and reasons, the
        as-of date, era notes and caveats."""
        return _safe(lambda: pack.package_signals(ecosystem, name))

    @server.tool(annotations=READ_ONLY)
    def repo_signals(repo: str) -> dict[str, Any]:
        """Signals for one repository (owner/name, a github.com URL or the numeric id): radar
        row, mapped packages and the last months of activity, split by era and period."""
        return _safe(lambda: pack.repo_signals(repo))

    @server.tool(annotations=READ_ONLY)
    def open_vulns(package: str) -> dict[str, Any]:
        """Open (not withdrawn) OSV advisories for a package, given as ecosystem/name
        (PyPI/requests) or a purl."""
        return _safe(lambda: pack.open_vulns(package))

    @server.tool(annotations=READ_ONLY)
    def scan_lockfile(text: str, kind: str | None = None) -> dict[str, Any]:
        """Parse a lockfile locally (requirements, poetry, uv, npm, pnpm, gosum; sniffed when
        kind is omitted) and return one signal summary per dependency."""
        keys = sorted({d.key for d in _safe_parse(text, kind)})
        rows = _safe(lambda: {"rows": [pack.summary(k) for k in keys]})["rows"]
        return {
            "kind": kind or lockfiles.sniff(text),
            "dependencies": len(keys),
            **pack.envelope(rows, *_gosum_note(kind, text)),
        }

    @server.tool(annotations=READ_ONLY)
    def diff_lockfiles(old: str, new: str, kind: str | None = None) -> dict[str, Any]:
        """Compare two versions of one lockfile and return signals for the added or changed
        dependencies only (removed ones are not listed)."""
        k = kind or lockfiles.sniff(new)
        changes = lockfiles.diff(_safe_parse(old, k) if old.strip() else [], _safe_parse(new, k))
        rows = _safe(
            lambda: {
                "rows": [
                    {"change": c.change, "old": list(c.old), "new": list(c.new)}
                    | pack.summary(c.key)
                    for c in changes
                ]
            }
        )["rows"]
        return {"kind": k, **pack.envelope(rows, *_gosum_note(k, new))}

    @server.tool(annotations=READ_ONLY)
    def compare(packages: list[str]) -> dict[str, Any]:
        """Side-by-side signals for the packages you name (ecosystem/name, at most 20), in your
        order. Keystone never suggests alternatives."""
        return _safe(lambda: pack.compare(packages))

    @server.resource(
        "keystone://semantic",
        name="semantic",
        description="What each pack table and column means, and the glossary.",
        mime_type="application/json",
    )
    def semantic() -> str:
        return json.dumps(semantic_notes(pack), indent=2)

    @server.resource(
        "keystone://limitations",
        name="limitations",
        description="The pack's as-of date, sources, privacy level and limitations.",
        mime_type="application/json",
    )
    def limitations() -> str:
        return json.dumps(pack.about(), indent=2)

    return server


def _safe(call: Any) -> dict[str, Any]:
    """Bad input becomes a clean tool error with the reason, not a crash."""
    try:
        result: dict[str, Any] = call()
    except (ValueError, duckdb.Error) as exc:  # LockfileError is a ValueError
        raise ToolError(str(exc)) from exc
    return result


def _safe_parse(text: str, kind: str | None) -> list[lockfiles.Dep]:
    try:
        return lockfiles.parse(text, kind)
    except lockfiles.LockfileError as exc:
        raise ToolError(str(exc)) from exc


def _gosum_note(kind: str | None, text: str) -> list[str]:
    if (kind or lockfiles.sniff(text)) == "gosum":
        return [
            "go.sum lists every module version whose code Go downloaded, not only the selected one."
        ]
    return []


__all__ = ["build", "semantic_notes"]
