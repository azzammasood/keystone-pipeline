"""Run dbt (programmatic invocation) with paths derived from a data root.

Orchestrators call `keystone warehouse build`, never dbt directly, so paths, the target and
the docs-coverage gate are the same everywhere. Paths are absolute with forward slashes:
DuckDB globs and dbt Jinja both accept them on Windows and Linux.
"""

import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from keystone.paths import REPO_ROOT

DBT_DIR = REPO_ROOT / "dbt"


@dataclass(frozen=True)
class WarehousePaths:
    root: Path

    @property
    def warehouse_db(self) -> Path:
        return self.root / "warehouse" / "keystone.duckdb"

    @property
    def rollup_db(self) -> Path:
        return self.root / "rollup" / "rollup.duckdb"

    @property
    def target_dir(self) -> Path:
        return self.root / "warehouse" / "dbt-target"

    @property
    def rollup_full_db(self) -> Path:
        return self.root / "rollup" / "rollup_full.duckdb"

    def env(self, rollup: Path | None = None) -> dict[str, str]:
        return {
            "KEYSTONE_DATA_ROOT": self.root.resolve().as_posix(),
            "KEYSTONE_WAREHOUSE_PATH": self.warehouse_db.resolve().as_posix(),
            "KEYSTONE_ROLLUP_PATH": (rollup or self.rollup_db).resolve().as_posix(),
            "DBT_TARGET_PATH": self.target_dir.resolve().as_posix(),
            "DBT_LOG_PATH": (self.target_dir / "logs").resolve().as_posix(),
            "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
        }


@contextmanager
def _environ(values: dict[str, str]) -> Iterator[None]:
    old = {k: os.environ.get(k) for k in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def full_rollup(paths: WarehousePaths) -> Path | None:
    """When the latest profile decision is `full`, copy that run's folded rollup tables from
    its Iceberg namespace into `rollup/rollup_full.duckdb` and return it, so the warehouse
    reads what the full engine produced (ADR-085). None for a `free` decision (production)."""
    from keystone.telemetry.metrics import produced_by
    from keystone.telemetry.runlog import read

    decided = produced_by(read(paths.root))
    ns = (decided or {}).get("namespace")
    if not decided or decided["profile"] != "full" or not ns:
        return None
    from keystone.rollup.compare import iceberg_connection
    from keystone.rollup.spec import rollups

    if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", ns):
        raise ValueError(f"not a safe namespace: {ns!r}")
    dest = paths.rollup_full_db
    stamp = dest.with_suffix(".run_id")
    if dest.exists() and stamp.exists() and stamp.read_text("utf-8") == decided["run_id"]:
        return dest  # already copied for this decision (dbt keeps the file open in-process)
    dest.unlink(missing_ok=True)
    con = iceberg_connection()
    try:
        con.execute(f"ATTACH '{dest.as_posix()}' AS full_rollup")
        for r in rollups():
            con.execute(
                f'CREATE TABLE full_rollup.main.{r.name} AS SELECT * FROM ice."{ns}".{r.name}'
            )
    finally:
        con.close()
    stamp.write_text(str(decided["run_id"]), "utf-8")
    return dest


def run_dbt(args: list[str], paths: WarehousePaths, target: str = "duckdb") -> bool:
    """`dbt <args>` in the project directory; True when every node succeeded."""
    from dbt.cli.main import dbtRunner  # heavy import, only when dbt is used

    rollup = full_rollup(paths) if target == "duckdb" else None
    missing = [p for p in (rollup or paths.rollup_db,) if not p.exists()]
    if missing:
        raise FileNotFoundError(f"run `keystone rollup run` first: {missing[0]} is missing")
    paths.warehouse_db.parent.mkdir(parents=True, exist_ok=True)
    from keystone.atlas.run import ensure_labels
    from keystone.evals.land import ensure_llm_tables
    from keystone.resolve.chooser import ensure_choices
    from keystone.sources.registry import RegistryPaths, ensure_tables

    ensure_tables(RegistryPaths(paths.root))  # Phase 7 sources read as empty until fetched
    ensure_choices(paths.root)
    ensure_labels(paths.root)  # F2 labels read as empty until the labeller runs
    ensure_llm_tables(paths.root)  # ADR-101: read as empty until a model or eval ran
    common = ["--project-dir", str(DBT_DIR), "--profiles-dir", str(DBT_DIR), "--target", target]
    with _environ(paths.env(rollup)):
        result = dbtRunner().invoke([*args, *common])
    return bool(result.success)


@dataclass(frozen=True)
class RunResults:
    nodes: int
    tests_passed: int
    tests_failed: int


def run_results(target_dir: Path) -> RunResults:
    """Counts from dbt's `run_results.json` of the last build."""
    path = target_dir / "run_results.json"
    if not path.exists():
        return RunResults(0, 0, 0)
    results = json.loads(path.read_text("utf-8"))["results"]
    tests = [r for r in results if r["unique_id"].startswith(("test.", "unit_test."))]
    return RunResults(
        nodes=len(results),
        tests_passed=sum(r["status"] == "pass" for r in tests),
        tests_failed=sum(r["status"] in ("fail", "error") for r in tests),
    )


def published_rows(paths: WarehousePaths) -> int:
    """Rows in the models tagged `publish` (marts and metrics), counted in the warehouse."""
    import duckdb

    manifest = json.loads((paths.target_dir / "manifest.json").read_text("utf-8"))
    models = [
        (n["schema"], n["name"])
        for n in manifest["nodes"].values()
        if n["resource_type"] == "model" and "publish" in n.get("tags", [])
    ]
    # Not read-only: dbt (same process) may still hold the file open read-write.
    con = duckdb.connect(str(paths.warehouse_db))
    try:
        total = 0
        for schema, name in models:
            row = con.execute(f'SELECT COUNT(*) FROM "{schema}"."{name}"').fetchone()
            total += int(row[0]) if row else 0
        return total
    finally:
        con.close()


def show_failed_tests(paths: WarehousePaths, target: str = "duckdb", limit: int = 30) -> int:
    """Print the first rows of each failed data test (`dbt show --inline` on its compiled SQL,
    through dbt's own connection), so a red build on Actions shows what failed. The warehouse
    holds repository and package data only. Returns the number of failed tests shown."""
    path = paths.target_dir / "run_results.json"
    if not path.exists():
        return 0
    failed = [
        r
        for r in json.loads(path.read_text("utf-8"))["results"]
        if r["unique_id"].startswith("test.") and r["status"] == "fail" and r.get("compiled_code")
    ]
    for r in failed:
        print(f"failed test {r['unique_id']} (first {limit} rows):", flush=True)
        run_dbt(["show", "--inline", r["compiled_code"], "--limit", str(limit)], paths, target)
    return len(failed)
