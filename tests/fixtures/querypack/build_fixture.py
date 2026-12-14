"""Build the fixture query pack in `tests/fixtures/querypack/pack/` (ADR-095).

Synthetic, for tests and the `keystone-check` demo only: every repository and package is named
`keystone-fixture-*`, so no number here can be mistaken for a signal about a real project. The
pack is built by the real `keystone.export.querypack.build` from a small warehouse, so its
tables and manifest have exactly the published shape.

    uv run python tests/fixtures/querypack/build_fixture.py
"""

import json
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from keystone.export import querypack

HERE = Path(__file__).parent
OUT = HERE / "pack"
PRODUCED = {"profile": "free", "fallback": False, "run_id": "fixture", "keystone_version": "0"}
NOW = datetime(2026, 12, 13, tzinfo=UTC)


def _warehouse(path: Path) -> None:
    con = duckdb.connect(str(path))
    con.execute("SET TimeZone = 'UTC'")
    con.execute("CREATE SCHEMA marts; CREATE SCHEMA metrics")
    con.execute(
        "CREATE TABLE marts.bridge_package_repo AS SELECT * FROM (VALUES "
        "('PyPI/Keystone_Fixture.Thin', 'github.com', 'keystone-fixture/thin', 101, "
        "'unique_name', 'high', 2, 'osv'), "
        "('PyPI/keystone-fixture-steady', 'github.com', 'keystone-fixture/steady', 102, "
        "'unique_name', 'high', 1, 'osv'), "
        "('Go/github.com/keystone-fixture/steady', 'github.com', 'keystone-fixture/steady', 102, "
        "'unique_name', 'medium', 1, 'osv'), "
        "('npm/@keystone-fixture/mid', 'github.com', 'keystone-fixture/mid', 103, 'unique_name', "
        "'low', 1, 'osv')) t(package_key, repo_host, repo_full_name, repo_id, repo_match, "
        "confidence, evidence_vulns, mapping_source)"
    )
    con.execute(
        "CREATE TABLE marts.dim_repo AS SELECT * FROM (VALUES "
        "(101, 'keystone-fixture/thin', TIMESTAMPTZ '2025-06-01', TIMESTAMPTZ '2025-11-20', "
        "'E2', 'E3', 40), "
        "(102, 'keystone-fixture/steady', TIMESTAMPTZ '2025-10-10', TIMESTAMPTZ '2025-11-28', "
        "'E3', 'E3', 300), "
        "(103, 'keystone-fixture/mid', TIMESTAMPTZ '2025-10-12', TIMESTAMPTZ '2025-11-15', "
        "'E3', 'E3', 90)) t(repo_id, repo_name, first_seen_at, last_seen_at, first_era, "
        "last_era, events)"
    )
    # the marts keep OSV's own spelling; the gate matches it by the canonical key
    con.execute(
        "CREATE TABLE marts.dim_package AS SELECT * FROM (VALUES "
        "('PyPI/Keystone_Fixture.Thin', 'PyPI', 'Keystone_Fixture.Thin', "
        "'pkg:pypi/keystone-fixture-thin', 2, 0, 1, TIMESTAMPTZ '2025-07-01', "
        "TIMESTAMPTZ '2025-11-01'), "
        "('PyPI/keystone-fixture-steady', 'PyPI', 'keystone-fixture-steady', "
        "'pkg:pypi/keystone-fixture-steady', 1, 0, 0, TIMESTAMPTZ '2025-10-15', "
        "TIMESTAMPTZ '2025-10-20'), "
        "('npm/@keystone-fixture/mid', 'npm', '@keystone-fixture/mid', "
        "'pkg:npm/%40keystone-fixture/mid', 1, 1, 0, TIMESTAMPTZ '2025-11-02', "
        "TIMESTAMPTZ '2025-11-03')) t(package_key, ecosystem, package_name, purl, vuln_count, "
        "malicious_vuln_count, withdrawn_vuln_count, first_vuln_published_at, "
        "last_vuln_modified_at)"
    )
    con.execute(
        "CREATE TABLE marts.fct_vuln AS SELECT * FROM (VALUES "
        "('GHSA-fixt-0001', 'PyPI/Keystone_Fixture.Thin', 'PyPI', 'Keystone_Fixture.Thin', "
        "TIMESTAMPTZ '2025-11-01', TIMESTAMPTZ '2025-11-01', NULL::TIMESTAMPTZ, false, "
        "'CRITICAL', false, 1), "
        "('GHSA-fixt-0002', 'PyPI/Keystone_Fixture.Thin', 'PyPI', 'Keystone_Fixture.Thin', "
        "TIMESTAMPTZ '2025-07-01', TIMESTAMPTZ '2025-08-01', TIMESTAMPTZ '2025-08-01', false, "
        "'HIGH', true, 0), "
        "('GHSA-fixt-0003', 'PyPI/keystone-fixture-steady', 'PyPI', 'keystone-fixture-steady', "
        "TIMESTAMPTZ '2025-10-15', TIMESTAMPTZ '2025-10-20', NULL::TIMESTAMPTZ, false, 'LOW', "
        "true, 2), "
        "('MAL-fixt-0004', 'npm/@keystone-fixture/mid', 'npm', '@keystone-fixture/mid', "
        "TIMESTAMPTZ '2025-11-02', TIMESTAMPTZ '2025-11-03', NULL::TIMESTAMPTZ, true, NULL, "
        "false, 0)) t(vuln_id, package_key, ecosystem, package_name, published_at, modified_at, "
        "withdrawn_at, is_malicious, severity_label, has_fixed, alias_count)"
    )
    cols = (
        "events, human_events, pushes, prs_opened, prs_closed, prs_merged, pr_merge_known, "
        "issues_opened, issues_closed, issue_comments, releases_published, members_added, "
        "stars, forks"
    )
    con.execute(
        "CREATE TABLE marts.fct_repo_day AS SELECT * FROM (VALUES "
        "(DATE '2025-06-01', 101, 'E2', 'p', 20, 18, 6, 3, 2, 2, 2, 4, 3, 5, 1, 0, 1, 0), "
        "(DATE '2025-10-02', 101, 'E2', 'p', 10, 9, 3, 1, 1, 1, 1, 2, 1, 2, 0, 0, 0, 0), "
        "(DATE '2025-10-20', 101, 'E3', 'p', 6, 5, 1, 1, 0, NULL, 0, 1, 0, 1, 0, 0, 0, 0), "
        "(DATE '2025-11-20', 101, 'E3', 'p', 4, 4, 0, 0, 0, NULL, 0, 1, 0, 0, 0, 0, 0, 0), "
        "(DATE '2025-10-10', 102, 'E3', 'p', 150, 140, 50, 20, 19, NULL, 0, 10, 9, 30, 2, 0, "
        "5, 2), "
        "(DATE '2025-11-28', 102, 'E3', 'p', 150, 145, 48, 22, 21, NULL, 0, 12, 12, 28, 3, 1, "
        "6, 1), "
        "(DATE '2025-10-12', 103, 'E3', 'p', 50, 45, 10, 5, 4, NULL, 0, 6, 3, 10, 1, 0, 2, 0), "
        "(DATE '2025-11-15', 103, 'E3', 'p', 40, 38, 8, 4, 3, NULL, 0, 5, 2, 8, 0, 0, 1, 0)) "
        f"t(activity_date, repo_id, era, completeness_period, {cols})"
    )
    con.execute(
        "CREATE TABLE metrics.metric_maint_v1_repo_day AS SELECT activity_date, repo_id, era, "
        "completeness_period, 'maint_v1' AS metric_version, prs_opened, prs_closed, prs_merged, "
        "pr_merge_known, issues_opened, issues_closed FROM marts.fct_repo_day WHERE era = 'E2'"
    )
    con.execute(
        "CREATE TABLE metrics.metric_maint_v2_repo_day AS SELECT activity_date, repo_id, era, "
        "completeness_period, 'maint_v2' AS metric_version, prs_opened, prs_closed, "
        "issues_opened, issues_closed FROM marts.fct_repo_day WHERE era = 'E3'"
    )
    con.close()


def _signal(name: str, sub: float, weight: float, reason: str) -> dict[str, object]:
    return {"name": name, "available": True, "sub": sub, "weight": weight, "reason": reason}


def _radar_row(
    repo_id: int,
    name: str,
    packages: list[str],
    fragility: float | None,
    rank: int | None,
    signals: list[dict[str, object]],
) -> dict[str, object]:
    scored = fragility is not None
    return {
        "repo_id": repo_id,
        "repo_name": name,
        "packages": packages,
        "score_version": "score_v1",
        "cut": "2025-12-01T00:00:00+00:00",
        "fragility": fragility,
        "criticality": 0.5 if scored else None,
        "risk": round(0.5 * fragility, 2) if fragility is not None else None,
        "coverage": 0.85 if scored else 0.2,
        "note": "Signals only; never a prediction.",
        "top_signals": signals,
        "scored": scored,
        "unscored_reason": None if scored else "below the weight coverage floor",
        "rank": rank,
    }


RADAR = [
    _radar_row(
        101,
        "keystone-fixture/thin",
        ["PyPI/keystone-fixture-thin"],
        82.0,
        1,
        [
            _signal("concentration", 0.95, 0.3, "fixture: one key carries most maintenance"),
            _signal("activity_trend", 0.8, 0.15, "fixture: activity fell over six months"),
            _signal("vulnerabilities", 0.9, 0.15, "fixture: an open critical advisory"),
        ],
    ),
    _radar_row(
        103,
        "keystone-fixture/mid",
        ["npm/@keystone-fixture/mid"],
        55.0,
        2,
        [_signal("contributor_churn", 0.6, 0.15, "fixture: half the keys are new this year")],
    ),
    _radar_row(
        102,
        "keystone-fixture/steady",
        ["Go/github.com/keystone-fixture/steady", "PyPI/keystone-fixture-steady"],
        20.0,
        3,
        [_signal("responsiveness", 0.2, 0.1, "fixture: issues closed within days")],
    ),
]


def build(out: Path = OUT) -> dict[str, object]:
    with tempfile.TemporaryDirectory() as tmp:
        wh = Path(tmp) / "wh.duckdb"
        _warehouse(wh)
        radar = Path(tmp) / "radar.json"
        radar.write_text(json.dumps({"rows": RADAR}), "utf-8")
        return querypack.build(wh, out, produced=PRODUCED, radar=radar, now=NOW)


if __name__ == "__main__":
    doc = build()
    print(f"fixture pack: {doc['row_count']} tables -> {OUT}")
