"""The query pack (ADR-094): scope, era split, manifest and size budget."""

import json
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import pytest

from keystone.export import envelope, querypack

PRODUCED = {"profile": "free", "fallback": False, "run_id": "r", "keystone_version": "0"}
NOW = datetime(2026, 12, 13, tzinfo=UTC)


def _warehouse(path: Path) -> Path:
    con = duckdb.connect(str(path))
    con.execute("CREATE SCHEMA marts; CREATE SCHEMA metrics")
    con.execute(
        "CREATE TABLE marts.bridge_package_repo AS SELECT * FROM (VALUES "
        "('npm/a', 'github.com', 'o/a', 1, 'exact', 1.0, 2, 'rule')) "
        "t(package_key, repo_host, repo_full_name, repo_id, repo_match, confidence, "
        "evidence_vulns, mapping_source)"
    )
    con.execute(
        "CREATE TABLE marts.dim_repo AS SELECT * FROM (VALUES "
        "(1, 'o/a', TIMESTAMPTZ '2025-01-01', TIMESTAMPTZ '2025-10-20', 'E2', 'E3', 9), "
        "(2, 'o/unmapped', TIMESTAMPTZ '2025-01-01', TIMESTAMPTZ '2025-10-20', 'E2', 'E3', 9)) "
        "t(repo_id, repo_name, first_seen_at, last_seen_at, first_era, last_era, events)"
    )
    con.execute(
        "CREATE TABLE marts.dim_package AS SELECT * FROM (VALUES "
        "('npm/a', 'npm', 'a', 'pkg:npm/a', 1, 0, 0, TIMESTAMPTZ '2024-01-01', "
        "TIMESTAMPTZ '2024-02-01')) t(package_key, ecosystem, package_name, purl, vuln_count, "
        "malicious_vuln_count, withdrawn_vuln_count, first_vuln_published_at, "
        "last_vuln_modified_at)"
    )
    con.execute(
        "CREATE TABLE marts.fct_vuln AS SELECT * FROM (VALUES "
        "('GHSA-1', 'npm/a', 'npm', 'a', TIMESTAMPTZ '2024-01-01', TIMESTAMPTZ '2024-02-01', "
        "NULL::TIMESTAMPTZ, false, 'HIGH', true, 1, 'f.zip', 'abc', TIMESTAMPTZ '2026-01-01'), "
        "('GHSA-2', 'npm/other', 'npm', 'other', TIMESTAMPTZ '2024-01-01', "
        "TIMESTAMPTZ '2024-02-01', NULL::TIMESTAMPTZ, false, 'LOW', true, 1, 'f.zip', 'abc', "
        "TIMESTAMPTZ '2026-01-01')) t(vuln_id, package_key, ecosystem, package_name, "
        "published_at, modified_at, withdrawn_at, is_malicious, severity_label, has_fixed, "
        "alias_count, source_file, source_sha256, fetched_at)"
    )
    day_cols = (
        "events, human_events, pushes, prs_opened, prs_closed, prs_merged, pr_merge_known, "
        "issues_opened, issues_closed, issue_comments, releases_published, members_added, "
        "stars, forks"
    )
    con.execute(
        "CREATE TABLE marts.fct_repo_day AS SELECT * FROM (VALUES "
        # October 2025 spans the 2025-10-07 break: E2 before, E3 after
        "(DATE '2025-10-01', 1, 'E2', 'p', 5, 4, 1, 1, 1, 1, 1, 1, 1, 1, 0, 0, 1, 0), "
        "(DATE '2025-10-02', 1, 'E2', 'p', 5, 4, 1, 1, 1, 1, 1, 1, 1, 1, 0, 0, 1, 0), "
        "(DATE '2025-10-20', 1, 'E3', 'p', 7, 6, 2, 1, 1, NULL, 0, 1, 1, 1, 1, 0, 0, 1), "
        "(DATE '2025-10-20', 2, 'E3', 'p', 7, 6, 2, 1, 1, NULL, 0, 1, 1, 1, 1, 0, 0, 1), "
        # a completeness-period boundary inside one day: two rows, one active day each period
        "(DATE '2025-09-30', 1, 'E2', 'p0', 1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0), "
        "(DATE '2025-09-30', 1, 'E2', 'p', 2, 2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)) "
        f"t(activity_date, repo_id, era, completeness_period, {day_cols})"
    )
    con.execute(
        "CREATE TABLE metrics.metric_maint_v1_repo_day AS SELECT activity_date, repo_id, era, "
        "completeness_period, 'maint_v1' AS metric_version, prs_opened, prs_closed, prs_merged, "
        "pr_merge_known, issues_opened, issues_closed, releases_published "
        "FROM marts.fct_repo_day WHERE era = 'E2'"
    )
    con.close()
    return path


def test_pack_scope_era_split_and_manifest(tmp_path: Path) -> None:
    wh = _warehouse(tmp_path / "wh.duckdb")
    radar = tmp_path / "radar.json"
    radar.write_text(json.dumps({"rows": [{"repo_id": 1, "top_signals": [{"name": "c"}]}]}))
    out = tmp_path / "site" / "querypack"
    doc = querypack.build(wh, out, produced=PRODUCED, radar=radar, now=NOW)
    envelope.validate(doc)  # the rows against contracts/querypack_row.schema.json
    tables = {r["table"]: r for r in doc["rows"]}
    # no E3 metric model in this warehouse: that table is left out, not faked
    assert set(tables) == {
        "dim_repo",
        "dim_package",
        "bridge_package_repo",
        "fct_vuln",
        "fct_repo_month",
        "metric_maint_v1_repo_month",
        "radar",
    }
    assert tables["dim_repo"]["rows"] == 1  # the unmapped repository is not in the pack
    assert tables["fct_vuln"]["rows"] == 1  # nor an advisory of an unmapped package
    months = duckdb.execute(
        "SELECT CAST(month AS VARCHAR), era, completeness_period, active_days, events "
        "FROM read_parquet(?) WHERE repo_id = 1 ORDER BY ALL",
        [str(out / "fct_repo_month.parquet")],
    ).fetchall()
    assert months == [  # one row per era and per completeness period, never mixed
        ("2025-09-01", "E2", "p", 1, 2),
        ("2025-09-01", "E2", "p0", 1, 1),
        ("2025-10-01", "E2", "p", 2, 10),
        ("2025-10-01", "E3", "p", 1, 7),
    ]
    cols = [c["name"] for c in tables["fct_vuln"]["columns"]]
    assert "source_file" not in cols
    assert doc["window"]["end"].startswith("2025-10-20")
    assert (out / "querypack.json").exists()


def test_pack_over_budget_fails(tmp_path: Path) -> None:
    wh = _warehouse(tmp_path / "wh.duckdb")
    out = tmp_path / "q"
    querypack.build(wh, out, produced=PRODUCED, now=NOW)
    before = sorted(p.name for p in out.iterdir())
    with pytest.raises(querypack.PackTooLarge):
        querypack.build(wh, out, produced=PRODUCED, max_bytes=100, now=NOW)
    assert sorted(p.name for p in out.iterdir()) == before  # the last good pack is untouched
    assert not (tmp_path / "q.staging").exists()


def test_a_failed_build_leaves_no_staging_directory(tmp_path: Path) -> None:
    broken = tmp_path / "broken.duckdb"
    duckdb.connect(str(broken)).close()  # no marts at all: the as-of query fails
    with pytest.raises(duckdb.Error):
        querypack.build(broken, tmp_path / "q", produced=PRODUCED, now=NOW)
    assert not (tmp_path / "q.staging").exists()
