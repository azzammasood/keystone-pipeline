"""The query pack (docs/ai-plan.md A2, ADR-094): the public marts as small Parquet files, one
data source for the CLI, the MCP server and later the browser (DuckDB-WASM).

Scope, chosen to fit the size budget (`MAX_BYTES`):
- repositories that a package maps to (`bridge_package_repo`), and their packages and OSV
  advisories;
- activity at **monthly** grain, one row per (month, repository, era, completeness period): a
  month that spans the 2025-10-07 payload break or a completeness-period boundary has one row
  per part, so a sum never silently mixes eras or periods (era-map.md). The
  versioned maintenance metrics keep their own tables, never one series;
- the latest radar rows from the site export, when it exists.

Repository and package level only: nothing here is per person (the pipeline's actor tables
never reach the warehouse marts this reads). `querypack.json` is the manifest in the export
envelope: per table its rows, bytes, SHA-256, grain and columns, and the pack's as-of date.
"""

import hashlib
import json
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

from keystone.export import envelope

VERSION = "v1"
MAX_BYTES = 50 * 1024 * 1024  # the whole pack; over it the export fails (ADR-094)
SOURCES = [
    {"name": "GH Archive", "url": "https://www.gharchive.org/"},
    {"name": "OSV", "url": "https://osv.dev/", "terms": "CC-BY 4.0 (osv.dev data license)"},
    {"name": "ecosyste.ms", "url": "https://ecosyste.ms/", "terms": "CC-BY-SA 4.0"},
]
LIMITATIONS = [
    "Only repositories that a package maps to are included, at monthly grain.",
    "A month that spans a payload era break or a completeness-period boundary has one row per "
    "part; compare counts only within one period, and a versioned metric only within its own "
    "version (metric_version).",
    "Package-to-repository mappings and OSV severities are today's snapshot, not point-in-time.",
]

_MAPPED = "SELECT DISTINCT repo_id FROM marts.bridge_package_repo WHERE repo_id IS NOT NULL"
_PACKAGES = "SELECT DISTINCT package_key FROM marts.bridge_package_repo"


def _monthly(model: str, sums: list[str], keys: list[str]) -> str:
    cols = ", ".join(f"CAST(SUM({c}) AS BIGINT) AS {c}" for c in sums)
    extra = "".join(f", {k}" for k in keys)
    return (
        "SELECT CAST(date_trunc('month', activity_date) AS DATE) AS month, repo_id, era, "
        f"completeness_period{extra}, "
        f"CAST(COUNT(DISTINCT activity_date) AS INTEGER) AS active_days, {cols} "
        f"FROM {model} WHERE repo_id IN ({_MAPPED}) "
        f"GROUP BY ALL ORDER BY month, repo_id, era, completeness_period"
    )


@dataclass(frozen=True)
class Table:
    name: str
    grain: str
    description: str
    sql: str

    @property
    def model(self) -> str:
        """The warehouse relation the table reads (its first FROM)."""
        return self.sql.split(" FROM ", 1)[1].split()[0]


TABLES = [
    Table(
        "dim_repo",
        "one row per mapped repository",
        "Repository id, current name and first and last activity seen in GH Archive.",
        "SELECT repo_id, repo_name, first_seen_at, last_seen_at, first_era, last_era, events "
        f"FROM marts.dim_repo WHERE repo_id IN ({_MAPPED}) ORDER BY repo_id",
    ),
    Table(
        "dim_package",
        "one row per mapped package",
        "Package named in OSV, with its advisory counts.",
        "SELECT package_key, ecosystem, package_name, purl, vuln_count, malicious_vuln_count, "
        "withdrawn_vuln_count, first_vuln_published_at, last_vuln_modified_at "
        f"FROM marts.dim_package WHERE package_key IN ({_PACKAGES}) ORDER BY package_key",
    ),
    Table(
        "bridge_package_repo",
        "one row per package and repository",
        "Which repository a package is developed in, with the evidence and confidence.",
        "SELECT package_key, repo_host, repo_full_name, repo_id, repo_match, confidence, "
        "evidence_vulns, mapping_source FROM marts.bridge_package_repo "
        "ORDER BY package_key, repo_full_name",
    ),
    Table(
        "fct_vuln",
        "one row per advisory and package",
        "OSV advisories of mapped packages (ids, dates, severity label, malicious flag).",
        "SELECT vuln_id, package_key, ecosystem, package_name, published_at, modified_at, "
        "withdrawn_at, is_malicious, severity_label, has_fixed, alias_count "
        f"FROM marts.fct_vuln WHERE package_key IN ({_PACKAGES}) ORDER BY vuln_id, package_key",
    ),
    Table(
        "fct_repo_month",
        "one row per month, repository, era and completeness period",
        "Monthly activity counts of mapped repositories (sums of fct_repo_day).",
        _monthly(
            "marts.fct_repo_day",
            [
                "events",
                "human_events",
                "pushes",
                "prs_opened",
                "prs_closed",
                "issues_opened",
                "issues_closed",
                "issue_comments",
                "releases_published",
                "members_added",
                "stars",
                "forks",
            ],
            [],
        ),
    ),
    Table(
        "metric_maint_v1_repo_month",
        "one row per month, repository, era and completeness period (E1-E2)",
        "Maintenance metric version 1 (needs the PR merged flag; not comparable with v2).",
        _monthly(
            "metrics.metric_maint_v1_repo_day",
            ["prs_opened", "prs_closed", "prs_merged", "issues_opened", "issues_closed"],
            ["metric_version"],
        ),
    ),
    Table(
        "metric_maint_v2_repo_month",
        "one row per month, repository, era and completeness period (E3)",
        "Maintenance metric version 2 (no PR merged flag; not comparable with v1).",
        _monthly(
            "metrics.metric_maint_v2_repo_day",
            ["prs_opened", "prs_closed", "issues_opened", "issues_closed"],
            ["metric_version"],
        ),
    ),
]


class PackTooLarge(RuntimeError):
    pass


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _columns(con: duckdb.DuckDBPyConnection, path: Path) -> list[dict[str, str]]:
    rows = con.execute(
        "SELECT column_name, column_type FROM (DESCRIBE SELECT * FROM read_parquet(?))",
        [str(path)],
    ).fetchall()
    return [{"name": str(n), "type": str(t)} for n, t in rows]


def _schemas(con: duckdb.DuckDBPyConnection) -> set[str]:
    return {
        f"{s}.{t}"
        for s, t in con.execute(
            "SELECT table_schema, table_name FROM information_schema.tables"
        ).fetchall()
    }


def build(
    warehouse: Path,
    out: Path,
    *,
    produced: dict[str, Any],
    radar: Path | None = None,
    max_bytes: int = MAX_BYTES,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Write the Parquet tables and `querypack.json`; return the manifest. Built in a staging
    directory and moved into place only when complete and within the budget, so a failure
    never leaves new tables beside an old manifest."""
    final = out
    out = final.with_name(final.name + ".staging")
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    try:
        con = duckdb.connect(str(warehouse), read_only=True)
        rows: list[dict[str, Any]] = []
        try:
            con.execute("SET TimeZone = 'UTC'")
            present = _schemas(con)
            for t in TABLES:
                if t.model not in present:
                    continue  # e.g. no E3 data yet: no v2 metric model; the manifest says so
                dest = out / f"{t.name}.parquet"
                con.execute(
                    f"COPY ({t.sql}) TO '{dest.as_posix()}' (FORMAT parquet, COMPRESSION zstd)"
                )
                rows.append(_row(con, t.name, t.grain, t.description, dest))
            as_of = con.execute("SELECT MAX(activity_date) FROM marts.fct_repo_day").fetchone()
        finally:
            con.close()
        if radar is not None and radar.exists():
            doc = json.loads(radar.read_text("utf-8"))
            if doc.get("rows"):
                dest = out / "radar.parquet"
                tmp = out / "radar.rows.json"
                tmp.write_text(json.dumps(doc["rows"]), "utf-8")
                c = duckdb.connect()
                try:
                    c.execute(
                        f"COPY (SELECT * FROM read_json_auto('{tmp.as_posix()}')) "
                        f"TO '{dest.as_posix()}' (FORMAT parquet, COMPRESSION zstd)"
                    )
                    rows.append(
                        _row(
                            c,
                            "radar",
                            "one row per scored repository",
                            "The latest radar: fragility, risk and the top signals per repository.",
                            dest,
                        )
                    )
                finally:
                    c.close()
                    tmp.unlink()
        total = sum(r["bytes"] for r in rows)
        if total > max_bytes:
            shutil.rmtree(out, ignore_errors=True)
            raise PackTooLarge(f"query pack is {total} bytes, over the {max_bytes}-byte budget")
        as_of_day = as_of[0] if as_of else None
        end = (
            datetime(as_of_day.year, as_of_day.month, as_of_day.day, tzinfo=UTC)
            if as_of_day
            else None
        )
        doc = envelope.wrap(
            "querypack",
            VERSION,
            rows,
            produced=produced,
            sources=SOURCES,
            window_end=end,
            limitations=LIMITATIONS,
            now=now,
        )
        (out / "querypack.json").write_bytes((json.dumps(doc, indent=2) + "\n").encode())
        shutil.rmtree(final, ignore_errors=True)
        out.rename(final)
        return doc
    except BaseException:
        shutil.rmtree(out, ignore_errors=True)  # never a partial pack in the site directory
        raise


def _row(
    con: duckdb.DuckDBPyConnection, name: str, grain: str, description: str, path: Path
) -> dict[str, Any]:
    n = con.execute("SELECT COUNT(*) FROM read_parquet(?)", [str(path)]).fetchone()
    return {
        "table": name,
        "path": f"querypack/{path.name}",
        "asset": f"querypack__{path.name}",
        "grain": grain,
        "description": description,
        "rows": int(n[0]) if n else 0,
        "bytes": path.stat().st_size,
        "sha256": _sha(path),
        "columns": _columns(con, path),
    }
