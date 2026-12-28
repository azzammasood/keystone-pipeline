"""Site exports (ADR-060) and the weekly brief (ADR-061)."""

import json
from pathlib import Path
from typing import Any

import duckdb
import jsonschema
import pytest

from keystone.export import envelope, site
from keystone.narrate import brief
from keystone.paths import CONTRACTS_DIR, DOCS_DIR

PRODUCED = {"profile": "free", "fallback": True, "run_id": "r1", "keystone_version": "0"}


def _comp(name: str, sub: float | None, weight: float) -> dict[str, Any]:
    return {
        "name": name,
        "available": sub is not None,
        "sub": sub,
        "weight": weight,
        "raw": {"internal": 1},
        "reason": f"{name} reason",
    }


def _score(rid: int, risk: float | None, frag: float | None) -> dict[str, Any]:
    return {
        "repo_id": rid,
        "score_version": "score_v1",
        "cut": "2026-10-01T00:00:00+00:00",
        "fragility": frag,
        "criticality": None if risk is None else 0.5,
        "risk": risk,
        "coverage": 0.9,
        "note": "signals only; not a prediction",
        "components": [
            _comp("concentration", 0.9, 0.3),
            _comp("trend", 0.1, 0.15),
            _comp("osv", None, 0.15),
            _comp("churn", 0.5, 0.15),
        ],
        "criticality_inputs": {"dependent_repos": 10},
    }


def test_benchmark_rows_read_the_measured_ladder() -> None:
    rows = site.benchmark_rows((DOCS_DIR / "benchmarks.md").read_text("utf-8"))
    assert len(rows) == 9 and {r["engine"] for r in rows} == {"DuckDB", "Spark", "Flink"}
    first = rows[0]  # oracle: docs/benchmarks.md section 1, first line
    assert first["rung"].startswith("1 hour") and first["input_rows"] == 46849
    assert first["wall_s"] == [2.9, 1.6] and first["peak_mb"] == [86.1, 86.0]
    assert rows[2]["engine"] == "Flink" and rows[2]["engine_s"] is None  # "-": not measured


def test_radar_ranks_by_risk_and_keeps_raw_internal() -> None:
    live = {"scores": [_score(1, None, 40.0), _score(2, 30.0, 60.0), _score(3, 45.0, 70.0)]}
    radar, pages = site.radar_and_pages(live, {2: site.Repo("o/two", ["npm/two"])})
    assert [r["repo_id"] for r in radar] == [3, 2, 1]
    # only scored rows are ranked; an unscored row carries its reason (radar v2, ADR-084)
    assert [(r["scored"], r["rank"]) for r in radar] == [(True, 1), (True, 2), (True, 3)]
    none = {**_score(4, None, None), "note": "insufficient data: 30% of the weight available"}
    more, _ = site.radar_and_pages({"scores": [*live["scores"], none]}, {})
    assert [(r["repo_id"], r["rank"]) for r in more] == [(3, 1), (2, 2), (1, 3), (4, None)]
    assert more[3]["scored"] is False and more[3]["unscored_reason"] == none["note"]
    assert more[0]["unscored_reason"] is None
    envelope.wrap("radar", "v2", more, produced=PRODUCED, sources=site.SCORE_SOURCES)
    assert [s["name"] for s in radar[0]["top_signals"]] == ["concentration", "churn", "trend"]
    assert radar[1]["repo_name"] == "o/two" and radar[1]["packages"] == ["npm/two"]
    assert "raw" not in json.dumps(radar + pages)
    doc = envelope.wrap("radar", "v2", radar, produced=PRODUCED, sources=site.SCORE_SOURCES)
    assert doc["row_count"] == 3
    with pytest.raises(jsonschema.ValidationError, match="radar row 0"):
        envelope.wrap(
            "radar",
            "v1",
            [{**radar[0], "actor": "x"}],  # a person field is refused by the row schema
            produced=PRODUCED,
            sources=site.SCORE_SOURCES,
        )


def test_repo_facts_fall_back_to_the_mapped_name_never_a_guess(tmp_path: Path) -> None:
    wh = tmp_path / "w.duckdb"
    con = duckdb.connect(str(wh))
    con.execute("CREATE SCHEMA marts")
    con.execute("CREATE TABLE marts.dim_repo (repo_id BIGINT, repo_name VARCHAR)")
    con.execute("INSERT INTO marts.dim_repo VALUES (1, 'Owner/One')")
    con.execute(
        "CREATE TABLE marts.map_package_repo (package_key VARCHAR, repo_host VARCHAR, "
        "repo_full_name VARCHAR, repo_id BIGINT, status VARCHAR)"
    )
    con.execute(
        "INSERT INTO marts.map_package_repo VALUES "
        "('npm/one', 'github.com', 'owner/one-old', 1, 'accepted'),"  # GH Archive name wins
        "('npm/two', 'github.com', 'o/two', 2, 'auto_exact'),"  # not in GH Archive: mapped
        "('npm/two-b', 'github.com', 'o/two', 2, 'accepted'),"
        "('npm/three', 'github.com', 'o/three', 3, 'accepted'),"  # two names: stays null
        "('npm/three-b', 'github.com', 'o/three-b', 3, 'accepted'),"
        "('npm/four', 'github.com', 'o/four', 4, 'suggested')"  # not accepted: stays null
    )
    con.close()
    facts = site.repo_facts(wh, [1, 2, 3, 4, 5])
    assert {i: f.name for i, f in facts.items()} == {
        1: "Owner/One",
        2: "o/two",
        3: None,
        4: None,
        5: None,
    }
    assert facts[2].packages == ["npm/two", "npm/two-b"] and facts[4].packages == []


FACTS = {
    "week": "2026-W43",
    "radar": {"repositories": 12, "top": [{"risk": 44.28}]},
    "data_freshness_target": "met",
}


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("12 repositories carry signals; the top risk is 44.28.", None),
        ("Week 43 of 2026 lists 12 repositories.", None),
        ("13 repositories carry signals.", "number not in the facts: 13"),
        ("The top project will be abandoned soon.", "banned wording"),
        ("We predict trouble for 12 repositories.", "banned wording"),
        ("Ask @someone about 12 repositories.", "banned wording"),
        ("", "empty text"),
        ("Twelve repositories carry signals.", "number in words"),
        ("Risk is .9 now for 12 repositories.", "number not in the facts: .9"),
        ("Top5 of 12 repositories.", "digit glued to letters"),
        ("Risk is 44.28k across 12 repositories.", "digit glued to letters"),
        ("Risk doubled for 12 repositories.", "number in words"),
        ("The top project will likely be abandoned.", "banned wording"),
        ("It could fail, with 12 repositories listed.", "banned wording"),
        ("Its maintainer was slow on 12 repositories.", "banned wording"),
        ("The irresponsible upkeep of 12 repositories.", "banned wording"),
    ],
)
def test_brief_check(text: str, reason: str | None) -> None:
    got = brief.check(text, FACTS)
    if reason is None:
        assert got is None
    else:
        assert (got or "").startswith(reason)


TWO = {
    "week": "2026-W43",
    "radar": {
        "repositories": 12,
        "top": [
            {"repository": "a/alpha", "risk": 44.28, "fragility": 61.5},
            {"repository": "b/beta", "risk": 30.1, "fragility": 12},
        ],
    },
}


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("a/alpha leads with risk 44.28 and fragility 61.5. b/beta follows at 30.1.", None),
        ("Of 12 repositories, a/alpha has risk 44.28.", None),  # 12 is a global number
        ("a/alpha and b/beta score 44.28 and 30.1.", None),  # both named in the sentence
        ("a/alpha has risk 30.1.", "number not attributed: 30.1"),  # b/beta's number
        ("a/alpha leads. Its risk is 44.28.", "number not attributed: 44.28"),  # unnamed
        ("b/beta has fragility 12 of 12 repositories.", None),  # also a global number
    ],
)
def test_brief_numbers_are_attributed_per_sentence(text: str, reason: str | None) -> None:
    got = brief.check(text, TWO)
    if reason is None:
        assert got is None
    else:
        assert (got or "").startswith(reason)


def _site(tmp_path: Path) -> Path:
    s = tmp_path / "site"
    s.mkdir()
    radar = envelope.wrap(
        "radar",
        "v1",
        [],
        produced=PRODUCED,
        sources=site.SCORE_SOURCES,
        status=("partial data", "partial data: 0.1% of hours"),
    )
    bt = envelope.wrap("backtest", "v1", [], produced=PRODUCED, sources=site.SCORE_SOURCES)
    (s / "radar.json").write_text(json.dumps(radar), encoding="utf-8")
    (s / "backtests.json").write_text(json.dumps(bt), encoding="utf-8")
    pm = {"freshness": {"status": "breach"}}
    (s / "pipeline_metrics.json").write_text(json.dumps(pm), encoding="utf-8")
    return s


def test_brief_rejects_then_accepts_caches_and_skips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(brief.envelope, "recorded_profile", lambda root: PRODUCED)
    s, cache = _site(tmp_path), tmp_path / "cache"
    answers = [
        "Risk rose by 7 points.",
        "The radar has 0 repositories: partial data, 0.1% of hours.",
    ]
    asked: list[str] = []

    def ask(system: str, user: str) -> str:
        asked.append(user)
        return answers[len(asked) - 1]

    row = brief.write_brief(s, cache, root=tmp_path, model="m:free", ask=ask)
    assert row["outcome"] == "written" and len(asked) == 2
    assert "refused (number not in the facts: 7)" in asked[1]
    doc = json.loads((s / "brief.json").read_text("utf-8"))
    envelope.validate(doc)
    assert doc["rows"][0]["text"] == answers[1]

    again = brief.write_brief(s, cache, root=tmp_path, model="m:free", ask=ask)
    assert again["outcome"] == "cached" and len(asked) == 2  # same input: never asked twice

    skipped = brief.write_brief(
        s,
        cache,
        root=tmp_path,
        model="other:free",
        ask=None,
        skip_reason="OPENROUTER_API_KEY is not set",
    )
    assert skipped["outcome"] == "skipped" and skipped["text"] is None
    assert json.loads((s / "brief.json").read_text("utf-8"))["status"]["state"] == "skipped"


def test_brief_facts_mention_freshness_only_when_missed(tmp_path: Path) -> None:
    s = _site(tmp_path)
    now = brief.datetime.now(brief.UTC)
    pm = json.loads((s / "pipeline_metrics.json").read_text("utf-8"))
    for status, want in (("ok", None), ("breach", "missed")):
        pm["freshness"]["status"] = status
        (s / "pipeline_metrics.json").write_text(json.dumps(pm), "utf-8")
        f = brief.facts(s, now)
        assert f.get("data_freshness_target") == want
        assert "engine_profile" not in f and "fell_back_from_full" not in f


def test_brief_never_publishes_a_failing_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(brief.envelope, "recorded_profile", lambda root: PRODUCED)
    row = brief.write_brief(
        _site(tmp_path),
        tmp_path / "c",
        root=tmp_path,
        model="m:free",
        ask=lambda s, u: "It will be compromised by 99 people.",
    )
    assert row["outcome"] == "rejected" and row["text"] is None
    assert not (tmp_path / "c").exists()  # a rejection is not cached


def test_stage_under_airflow_records_the_orchestrator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from keystone.telemetry import metrics as tm
    from keystone.telemetry.runlog import Stage, read

    monkeypatch.setenv("AIRFLOW_CTX_DAG_ID", "keystone_pipeline")
    monkeypatch.setenv("AIRFLOW_CTX_TASK_ID", "export_site")
    monkeypatch.setenv("AIRFLOW_VERSION", "3.3.2")
    with Stage(tmp_path, "export", "keystone", "0"):
        pass
    (rec,) = read(tmp_path)
    assert rec.detail["orchestrator"] == {"dag": "keystone_pipeline", "task": "export_site"}
    names = {e["name"]: e["version"] for e in tm.engines([rec], rec.run_id)}
    assert names == {"keystone": "0", "airflow": "3.3.2"}


def test_brief_model_error_is_published_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(brief.envelope, "recorded_profile", lambda root: PRODUCED)

    def down(system: str, user: str) -> str:
        raise RuntimeError("free daily quota used up")

    s = _site(tmp_path)
    row = brief.write_brief(s, tmp_path / "c", root=tmp_path, model="m:free", ask=down)
    assert row["outcome"] == "error" and row["text"] is None
    assert "RuntimeError: free daily quota" in row["detail"]
    envelope.validate(json.loads((s / "brief.json").read_text("utf-8")))


def test_cached_brief_is_checked_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(brief.envelope, "recorded_profile", lambda root: PRODUCED)
    s, cache = _site(tmp_path), tmp_path / "cache"
    f = brief.facts(s, brief.datetime.now(brief.UTC))
    sha = brief.input_sha256(f, "m:free")
    cache.mkdir()
    stale = brief._row(f, "It will likely be abandoned.", "m:free", sha, "written", "")
    (cache / f"{sha}.json").write_text(json.dumps(stale), encoding="utf-8")
    row = brief.write_brief(s, cache, root=tmp_path, model="m:free", ask=None, skip_reason="x")
    assert row["outcome"] == "skipped"  # the stale cached text was not republished


def test_workflow_guards() -> None:
    import yaml

    from keystone.paths import REPO_ROOT

    wf = REPO_ROOT / ".github" / "workflows"
    ingest = yaml.safe_load((wf / "ingest.yml").read_text("utf-8"))["jobs"]
    assert "needs.guard.outputs.busy != 'true'" in ingest["ingest"]["if"]
    assert 'select(.status != "completed")' in ingest["guard"]["steps"][0]["run"]
    publish = yaml.safe_load((wf / "publish.yml").read_text("utf-8"))["jobs"]
    assert "needs.guard.outputs.data == 'true'" in publish["publish"]["if"]
    assert "--ref refs/heads/main" in publish["guard"]["steps"][0]["run"]
    assert "env" not in publish["publish"]  # the salt is scoped to the cache steps only


def _atlas_warehouse(path: Path, *, labels: bool = True) -> Path:

    con = duckdb.connect(str(path))
    con.execute("CREATE SCHEMA marts")
    con.execute(
        "CREATE TABLE marts.fct_vuln (vuln_id VARCHAR, package_key VARCHAR, "
        "published_at TIMESTAMPTZ)"
    )
    con.execute(
        "INSERT INTO marts.fct_vuln VALUES "
        "('GHSA-a', 'npm/debug', '2025-09-08 18:00:00+00'), "
        "('GHSA-a', 'npm/debug-extra', '2025-09-09 10:00:00+00')"
    )
    con.execute(
        "CREATE TABLE marts.map_package_repo (package_key VARCHAR, repo_id BIGINT, "
        "repo_full_name VARCHAR, status VARCHAR)"
    )
    con.execute(
        "INSERT INTO marts.map_package_repo VALUES ('npm/debug', 7, 'debug-js/debug', "
        "'accepted'), ('npm/debug-extra', 7, 'debug-js/debug', 'auto_exact'), "
        "('npm/debug', 9, 'someone/fork', 'rejected')"
    )
    if labels:
        con.execute(
            "CREATE TABLE marts.fct_incident_label (vuln_id VARCHAR, incident_class VARCHAR, "
            "is_repo_level BOOLEAN, model VARCHAR, second_model VARCHAR, prompt_version VARCHAR, "
            "labelled_at TIMESTAMPTZ)"
        )
        con.execute(
            "INSERT INTO marts.fct_incident_label VALUES ('GHSA-a', 'account_takeover', true, "
            "'m1', 'm2', 'atlas-v1', '2026-12-17 10:30:00+00'), ('GHSA-gone', "
            "'typosquat_or_new_package', false, 'm1', 'm2', 'atlas-v1', '2026-12-16 10:00:00+00')"
        )
    con.close()
    return path


def test_atlas_rows_join_packages_and_accepted_repos_only(tmp_path: Path) -> None:

    rows = site.atlas_rows(_atlas_warehouse(tmp_path / "w.duckdb"))
    assert rows is not None and [r["vuln_id"] for r in rows] == ["GHSA-a", "GHSA-gone"]
    a, gone = rows
    assert a["packages"] == ["npm/debug", "npm/debug-extra"]
    assert a["repos"] == [{"repo_id": 7, "repo_full_name": "debug-js/debug"}]  # no rejected map
    assert a["published_at"] == "2025-09-08T18:00:00+00:00" and a["is_repo_level"] is True
    assert gone["packages"] == [] and gone["repos"] == [] and gone["published_at"] is None


def test_atlas_rows_name_no_repository_for_new_packages(tmp_path: Path) -> None:
    con = duckdb.connect(str(_atlas_warehouse(tmp_path / "w.duckdb")))
    con.execute(
        "UPDATE marts.fct_incident_label SET incident_class = 'typosquat_or_new_package', "
        "is_repo_level = false WHERE vuln_id = 'GHSA-a'"
    )
    con.close()
    rows = site.atlas_rows(tmp_path / "w.duckdb")
    assert rows is not None and rows[0]["packages"] and rows[0]["repos"] == []
    schema = json.loads((CONTRACTS_DIR / "incident_atlas_row.schema.json").read_text("utf-8"))
    for r in rows:
        jsonschema.validate(r, schema)


def test_atlas_rows_none_before_labelling(tmp_path: Path) -> None:
    assert site.atlas_rows(_atlas_warehouse(tmp_path / "w.duckdb", labels=False)) is None
    assert site.atlas_rows(tmp_path / "missing.duckdb") is None
