"""Read-only queries over a local query pack (ADR-094, ADR-095).

The pack is opened as DuckDB views over its Parquet files, after each file's size and SHA-256
are checked against `querypack.json`; a mismatch refuses the pack. The pack's tables are never
changed: what the gate needs beyond them (the canonical package key, a fragility percentile) is
computed in views here. Every answer is rows plus caveats: the pack's as-of date, its
`limitations`, era notes, and the reminder that these are signals, not predictions.

Repository and package level only: the pack holds nothing per person.
"""

import hashlib
import json
import re
import threading
from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

import duckdb

from keystone.gate.lockfiles import normalise

METHOD_URL = "https://github.com/azzammasood/keystone-pipeline/blob/main/docs/DECISIONS.md"
SIGNALS_NOTE = (
    "Signals, not predictions: a high fragility says the maintenance signals are thin, never "
    "that a project will be abandoned. Repository and package level only."
)
VERSIONS_NOTE = (
    "The pack lists advisories per package, not affected version ranges: check whether your "
    "pinned version is affected in the advisory itself."
)
MAX_COMPARE = 20
RECENT_MONTHS = 6
# OSV ecosystem names, matched case-insensitively ("pypi" -> "PyPI")
ECOSYSTEMS = ["PyPI", "npm", "Go", "crates.io", "Maven", "NuGet", "RubyGems", "Packagist"]

_ALIASES = {"golang": "Go", "cargo": "crates.io", "pip": "PyPI", "python": "PyPI"}
_NORM_SQL = (
    "CASE WHEN ecosystem = 'PyPI' THEN 'PyPI/' || lower(regexp_replace(package_name, "
    "'[-_.]+', '-', 'g')) WHEN ecosystem = 'NuGet' THEN 'NuGet/' || lower(package_name) "
    "ELSE ecosystem || '/' || package_name END"
)
_KEY_NORM_SQL = (
    "CASE WHEN split_part(package_key, '/', 1) = 'PyPI' THEN 'PyPI/' || lower(regexp_replace("
    "substr(package_key, 6), '[-_.]+', '-', 'g')) WHEN split_part(package_key, '/', 1) = 'NuGet' "
    "THEN 'NuGet/' || lower(substr(package_key, 7)) ELSE package_key END"
)


_DERIVED = {"pkg", "bridge", "vuln", "radar_pct"}  # views this module adds


class PackError(RuntimeError):
    """The pack is missing, incomplete or does not match its manifest."""


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _plain(value: Any) -> Any:
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    return value


def canonical(ecosystem: str, name: str) -> str:
    e = _ALIASES.get(ecosystem.strip().lower(), ecosystem.strip())
    eco = next((x for x in ECOSYSTEMS if x.lower() == e.lower()), e)
    return f"{eco}/{normalise(eco, name.strip())}"


def parse_package(package: str) -> str:
    """`PyPI/requests`, `pypi:requests` or a purl (`pkg:pypi/requests@2.0`) to a canonical key."""
    p = package.strip()
    if p.startswith("pkg:"):
        body = p[4:].split("?", 1)[0].split("#", 1)[0]
        typ, _, rest = body.partition("/")
        at = rest.rfind("@")
        if at > 0:  # a version; a leading @ is an npm scope
            rest = rest[:at]
        eco = {"pypi": "PyPI", "npm": "npm", "golang": "Go", "cargo": "crates.io"}.get(
            typ.lower(), typ
        )
        return canonical(eco, rest.replace("%40", "@"))
    cut = min((i for i in (p.find("/"), p.find(":")) if i > 0), default=-1)
    if cut > 0:  # whichever separator comes first: npm:@scope/pkg, PyPI/requests
        return canonical(p[:cut], p[cut + 1 :])
    raise ValueError(f"package {package!r}: give it as ecosystem/name, e.g. PyPI/requests")


class Pack:
    def __init__(self, root: Path, *, verify: bool = True) -> None:
        manifest = root / "querypack.json"
        if not manifest.exists():
            raise PackError(f"no querypack.json in {root} (run `keystone mcp fetch-pack`)")
        self.root = root
        self.manifest: dict[str, Any] = json.loads(manifest.read_text("utf-8"))
        if self.manifest.get("dataset") != "querypack":
            raise PackError(f"{manifest} is not a query pack manifest")
        self.tables: dict[str, dict[str, Any]] = {r["table"]: r for r in self.manifest["rows"]}
        self.con = duckdb.connect()
        self._lock = threading.Lock()
        self.con.execute("SET TimeZone = 'UTC'")
        for name, row in self.tables.items():
            path = root / Path(row["path"]).name
            if not path.exists():
                raise PackError(f"pack table {name} missing: {path}")
            if verify and (path.stat().st_size != row["bytes"] or _sha(path) != row["sha256"]):
                raise PackError(f"pack table {name} does not match querypack.json (size or hash)")
            if not re.fullmatch(r"[a-z][a-z0-9_]*", name) or name in _DERIVED:
                raise PackError(f"pack table name not allowed: {name!r}")
            literal = path.resolve().as_posix().replace("'", "''")
            self.con.execute(f"CREATE VIEW {name} AS SELECT * FROM read_parquet('{literal}')")
        for needed in ("dim_package", "bridge_package_repo", "fct_vuln", "dim_repo"):
            if needed not in self.tables:
                raise PackError(f"pack has no {needed} table")
        self.con.execute(f"CREATE VIEW pkg AS SELECT *, {_NORM_SQL} AS norm_key FROM dim_package")
        self.con.execute(
            f"CREATE VIEW bridge AS SELECT *, {_KEY_NORM_SQL} AS norm_key FROM bridge_package_repo"
        )
        self.con.execute(f"CREATE VIEW vuln AS SELECT *, {_NORM_SQL} AS norm_key FROM fct_vuln")
        self.has_radar = "radar" in self.tables
        if self.has_radar:
            # percentile among scored repositories: the share with fragility at or below this one
            self.con.execute(
                "CREATE VIEW radar_pct AS SELECT *, CASE WHEN scored THEN round(100 * cume_dist() "
                "OVER (PARTITION BY scored ORDER BY fragility), 1) END AS fragility_percentile, "
                "count(*) FILTER (WHERE scored) OVER () AS scored_repos FROM radar"
            )

    def close(self) -> None:
        self.con.close()

    def __enter__(self) -> "Pack":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- metadata -------------------------------------------------------------------------
    @property
    def as_of(self) -> str | None:
        end = self.manifest.get("window", {}).get("end")
        return str(end) if end else None

    def caveats(self, *extra: str) -> list[str]:
        out = [SIGNALS_NOTE, *self.manifest.get("limitations", []), *extra]
        if not self.has_radar:
            out.append("This pack has no radar table: no fragility or risk scores, only activity.")
        return out

    def about(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of,
            "generated_at": self.manifest.get("generated_at"),
            "dataset_version": self.manifest.get("dataset_version"),
            "produced_by": self.manifest.get("produced_by"),
            "sources": self.manifest.get("sources", []),
            "privacy": self.manifest.get("privacy"),
            "corrections": self.manifest.get("corrections"),
            "method": METHOD_URL,
            "limitations": self.caveats(VERSIONS_NOTE),
            "tables": [
                {k: r[k] for k in ("table", "grain", "description", "rows", "columns")}
                for r in self.manifest["rows"]
            ],
        }

    # -- queries ----------------------------------------------------------------------------
    def _rows(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        with self._lock:  # tools run in worker threads; one connection, one query at a time
            cur = self.con.execute(sql, list(params))
            cols = [d[0] for d in cur.description]
            rows = cur.fetchall()
        return [_plain(dict(zip(cols, r, strict=True))) for r in rows]

    def envelope(self, rows: Any, *extra: str) -> dict[str, Any]:
        return {
            "as_of": self.as_of,
            "method": METHOD_URL,
            "rows": rows,
            "caveats": self.caveats(*extra),
        }

    def _radar_for(self, repo_ids: list[int]) -> list[dict[str, Any]]:
        if not self.has_radar or not repo_ids:
            return []
        return self._rows(
            "SELECT repo_id, repo_name, score_version, cut, scored, unscored_reason, rank, "
            "fragility, fragility_percentile, scored_repos, criticality, risk, coverage, "
            "top_signals FROM radar_pct WHERE list_contains(?, repo_id) ORDER BY repo_id",
            [repo_ids],
        )

    def _era_notes(self, repos: list[dict[str, Any]]) -> list[str]:
        notes = []
        for r in repos:
            if r.get("first_era") and r.get("first_era") != r.get("last_era"):
                notes.append(
                    f"{r['repo_name']}: activity spans payload eras {r['first_era']} to "
                    f"{r['last_era']}; maintenance metric v1 (E1-E2) and v2 (E3) are separate "
                    "series and are never compared."
                )
        return notes

    def _packages(self, key: str) -> dict[str, Any]:
        pkg = self._rows(
            "SELECT package_key, ecosystem, package_name, purl, vuln_count, malicious_vuln_count, "
            "withdrawn_vuln_count FROM pkg WHERE norm_key = ? ORDER BY package_key",
            [key],
        )
        bridge = self._rows(
            "SELECT b.repo_full_name, b.repo_id, b.repo_match, b.confidence, b.mapping_source "
            "FROM bridge b WHERE b.norm_key = ? ORDER BY b.repo_full_name",
            [key],
        )
        vulns = self._rows(
            "SELECT count(*) AS open_advisories, "
            "count(*) FILTER (WHERE upper(severity_label) = 'CRITICAL') AS critical, "
            "count(*) FILTER (WHERE upper(severity_label) = 'HIGH') AS high, "
            "count(*) FILTER (WHERE upper(severity_label) = 'CRITICAL' "
            "AND NOT coalesce(has_fixed, false)) AS critical_without_fix, "
            "count(*) FILTER (WHERE upper(severity_label) = 'HIGH' "
            "AND NOT coalesce(has_fixed, false)) AS high_without_fix, "
            "count(*) FILTER (WHERE is_malicious) AS malicious, "
            "count(*) FILTER (WHERE NOT coalesce(has_fixed, false)) AS without_fix "
            "FROM vuln WHERE norm_key = ? AND withdrawn_at IS NULL",
            [key],
        )[0]
        return {"package": pkg, "repositories": bridge, "advisories": vulns}

    def package_signals(self, ecosystem: str, name: str) -> dict[str, Any]:
        key = canonical(ecosystem, name)
        found = self._packages(key)
        ids = sorted({int(r["repo_id"]) for r in found["repositories"] if r["repo_id"] is not None})
        repos = self._rows(
            "SELECT repo_id, repo_name, first_seen_at, last_seen_at, first_era, last_era "
            "FROM dim_repo WHERE list_contains(?, repo_id) ORDER BY repo_id",
            [ids],
        )
        in_pack = bool(found["package"] or found["repositories"])
        row = {
            "package_key": key,
            "in_pack": in_pack,
            **found,
            "repository_activity": repos,
            "radar": self._radar_for(ids),
        }
        extra = (
            [] if in_pack else [f"{key} is not in the pack: no signal, which is not a clean bill."]
        )
        return self.envelope(row, *extra, *self._era_notes(repos))

    def repo_signals(self, repo: str) -> dict[str, Any]:
        r = repo.strip().removeprefix("https://github.com/").removesuffix(".git").strip("/")
        param: list[Any]
        if r.isdigit():
            where, param = "repo_id = ?", [int(r)]
        else:
            where, param = "lower(repo_name) = lower(?)", [r]
        repos = self._rows(
            "SELECT repo_id, repo_name, first_seen_at, last_seen_at, first_era, last_era, events "
            f"FROM dim_repo WHERE {where}",
            param,
        )
        ids = [int(x["repo_id"]) for x in repos]
        if not ids and not r.isdigit():  # a renamed repository: the mapping still names it
            ids = [
                int(x["repo_id"])
                for x in self._rows(
                    "SELECT DISTINCT repo_id FROM bridge WHERE lower(repo_full_name) = lower(?) "
                    "AND repo_id IS NOT NULL",
                    [r],
                )
            ]
        packages = self._rows(
            "SELECT package_key, repo_match, confidence FROM bridge "
            "WHERE list_contains(?, repo_id) ORDER BY package_key",
            [ids],
        )
        months = []
        if "fct_repo_month" in self.tables and ids:
            months = self._rows(
                "SELECT * FROM fct_repo_month WHERE list_contains(?, repo_id) AND month >= "
                "(SELECT max(month) FROM fct_repo_month) - INTERVAL (? - 1) MONTH "
                "ORDER BY repo_id, month, era, completeness_period",
                [ids, RECENT_MONTHS],
            )
        row = {
            "repo": r,
            "in_pack": bool(ids),
            "repositories": repos,
            "packages": packages,
            "radar": self._radar_for(ids),
            "recent_months": months,
        }
        extra = (
            [] if ids else [f"{r} is not in the pack (only repositories a package maps to are)."]
        )
        return self.envelope(row, *extra, *self._era_notes(repos))

    def open_vulns(self, package: str) -> dict[str, Any]:
        key = parse_package(package)
        rows = self._rows(
            "SELECT vuln_id, package_key, published_at, modified_at, is_malicious, "
            "severity_label, has_fixed, alias_count FROM vuln "
            "WHERE norm_key = ? AND withdrawn_at IS NULL ORDER BY published_at DESC, vuln_id",
            [key],
        )
        return self.envelope(
            {"package_key": key, "open_advisories": rows},
            VERSIONS_NOTE,
            "Open means not withdrawn in OSV, not unfixed: has_fixed says whether a fix release "
            "is named. Severity is the database's own label, if any.",
        )

    def summary(self, key: str) -> dict[str, Any]:
        """One flat row per package: what the gate's table and policy read."""
        found = self._packages(key)
        ids = sorted({int(r["repo_id"]) for r in found["repositories"] if r["repo_id"] is not None})
        radar = [x for x in self._radar_for(ids) if x.get("scored")]
        top = max(radar, key=lambda x: x.get("fragility") or 0, default=None)
        return {
            "package_key": key,
            "in_pack": bool(found["package"] or found["repositories"]),
            "repositories": [r["repo_full_name"] for r in found["repositories"]],
            "fragility": top.get("fragility") if top else None,
            "fragility_percentile": top.get("fragility_percentile") if top else None,
            "risk": top.get("risk") if top else None,
            "score_version": top.get("score_version") if top else None,
            "top_signals": [s.get("name") for s in (top.get("top_signals") or [])] if top else [],
            **found["advisories"],
        }

    def compare(self, packages: Sequence[str]) -> dict[str, Any]:
        if len(packages) > MAX_COMPARE:
            raise ValueError(f"compare takes at most {MAX_COMPARE} packages")
        rows = [self.summary(parse_package(p)) for p in packages]
        return self.envelope(
            rows,
            "Only the packages you named, in your order; Keystone never suggests alternatives.",
            VERSIONS_NOTE,
        )
