"""`keystone score ...`: live score, explanations and point-in-time backtests (Phase 8, ADR-044).

Kept out of cli.py (one `add_typer` line there).
"""

import json as jsonlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer

from keystone.paths import DATA_DIR, DOCS_DIR
from keystone.score import backtest as bt
from keystone.score import model, signals

score_app = typer.Typer(
    no_args_is_help=True, help="Rule-based score, explanations, backtests (Phase 8)."
)

ROLLUP = DATA_DIR / "rollup" / "rollup.duckdb"
WAREHOUSE = DATA_DIR / "warehouse" / "keystone.duckdb"
OUT = DATA_DIR / "score"


def _cut(month: str | None) -> datetime:
    if month is None:
        return signals.month_start(datetime.now(UTC))
    y, m = month.split("-")
    return datetime(int(y), int(m), 1, tzinfo=UTC)


def live_scores(inp: signals.Inputs, cut: datetime) -> list[dict[str, Any]]:
    """Scores at `cut` for every repository a package maps to (status accepted or auto_exact)."""
    if not inp.vuln_data:
        raise typer.BadParameter("the live score needs the warehouse (mapped repositories)")
    w = signals.Window(cut)
    ids = [int(r[0]) for r in inp.con.execute("SELECT DISTINCT repo_id FROM mapped").fetchall()]
    sig = signals.compute(inp, w, ids)
    crit = signals.criticality_inputs(inp, ids)
    out = []
    for rid in sorted(sig):
        c = crit.get(rid, {})
        sc = model.score(
            rid, cut.isoformat(), sig[rid], model.criticality(c.get("dependent_repos"))
        )
        d = sc.as_dict()
        d["criticality_inputs"] = c
        out.append(d)
    return out


@score_app.command("live")
def score_live(
    month: str = typer.Option(None, help="Cut month YYYY-MM (default: the current UTC month)."),
    rollup: Path = typer.Option(ROLLUP, help="Rollup DuckDB file or directory of Parquet."),
    warehouse: Path = typer.Option(WAREHOUSE, help="Warehouse DuckDB file."),
    out: Path = typer.Option(OUT / "live.json", help="Output JSON."),
    allow_partial: bool = typer.Option(
        False, help="Score even when the rollup misses hours of the window (testing only)."
    ),
    extra_rollup: Path | None = typer.Option(
        None, help="A later rollup DuckDB file: its days after the base's last day are added."
    ),
) -> None:
    """Score every mapped repository on the 12 months before the cut, with explanations.
    Without --allow-partial, a window the rollup does not cover is reported, not scored."""
    from keystone import __version__
    from keystone.lineage import datasets as lds
    from keystone.telemetry.runlog import Stage

    cut = _cut(month)
    extra = extra_rollup if isinstance(extra_rollup, Path) else None  # direct calls
    # the run log and lineage go to the data root that holds score/ (ADR-085)
    stage = Stage(
        out.parent.parent,
        "score-live",
        "keystone-score",
        __version__,
        inputs=lds.score_inputs(),
        outputs=[lds.score_live()],
    )
    with stage:
        res = _score_live(cut, rollup, warehouse, extra, allow_partial)
        stage.records_out = int(res["repos"])
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(jsonlib.dumps(res, indent=2, default=str) + "\n", encoding="utf-8")
    typer.echo(
        f"{model.SCORE_VERSION} cut {cut:%Y-%m-%d}: {res['scored']} of {res['repos']} "
        f"repositories scored ({res['mapped']} mapped); window hours covered "
        f"{res['hour_coverage']:.1%}; {res['note']} -> {out}"
    )


def _score_live(
    cut: datetime, rollup: Path, warehouse: Path, extra: Path | None, allow_partial: bool
) -> dict[str, Any]:
    inp = signals.open_inputs(rollup, warehouse, extra)
    try:
        cov = signals.hour_coverage(inp, signals.Window(cut))
        partial = cov < bt.MIN_HOUR_COVERAGE
        rows = [] if partial and not allow_partial else live_scores(inp, cut)
        mapped = (
            int(inp.con.execute("SELECT count(DISTINCT repo_id) FROM mapped").fetchone()[0])  # type: ignore[index]
            if inp.vuln_data
            else None
        )
    finally:
        inp.close()
    scored = [r for r in rows if r["fragility"] is not None]
    res = {
        "score_version": model.SCORE_VERSION,
        "cut": cut.isoformat(),
        "hour_coverage": cov,
        # mapped: repositories a package maps to; repos: those with activity in the window
        # (one row each); scored: those with a fragility (ADR-084)
        "mapped": mapped,
        "repos": len(rows),
        "scored": len(scored),
        "note": "signals only; not a prediction"
        if not partial
        else f"partial data: the rollup holds {cov:.1%} of the window's hours"
        + ("" if allow_partial else "; not scored"),
        "scores": rows,
    }
    return res


@score_app.command("explain")
def score_explain(
    repo_id: int | None = typer.Argument(None, help="Repository id (or --repo)."),
    repo: int | None = typer.Option(None, "--repo", help="Repository id."),
    path: Path = typer.Option(OUT / "live.json", help="Live score JSON."),
    previous: Path | None = typer.Option(
        None, help="A published project_pages.json of an earlier cut (for the movement)."
    ),
    root: Path = typer.Option(DATA_DIR, help="Data directory (LLM ledger)."),
    template: bool = typer.Option(False, help="Template sentences only, never the model."),
    as_json: bool = typer.Option(False, "--json", help="Print the explanation as JSON."),
) -> None:
    """One repository's score: every component, its exact share of the fragility, what would
    change the signal (counterfactuals) and the movement since the previous cut (ADR-098)."""
    from keystone.export.site import previous_scores
    from keystone.llm.chain import Chain, WouldCost
    from keystone.score import explain as ex
    from keystone.score import explain_prose as ep

    rid = repo if repo is not None else repo_id
    if rid is None:
        raise typer.BadParameter("give a repository id (argument or --repo)")
    res = jsonlib.loads(path.read_text(encoding="utf-8"))
    row = next((r for r in res["scores"] if r["repo_id"] == rid), None)
    if row is None:
        raise typer.BadParameter(f"repository {rid} is not in {path}")
    pop = [float(r["fragility"]) for r in res["scores"] if r["fragility"] is not None]
    prev_doc = jsonlib.loads(previous.read_text("utf-8")) if previous else None
    expl = ex.explain(row, pop, previous_scores(prev_doc, row["cut"]).get(rid))
    if expl is not None:
        narrator = ep.Narrator(skip_reason="--template")
        if not template:
            chain = Chain("explain", root)
            if not chain.cfg.feature("explain").enabled:
                narrator.skip_reason = "the explainer is switched off in config/llm.yml"
            elif not chain.configured():
                narrator.skip_reason = "no language-model key is set"
            else:
                ask, who = ep.chain_ask(chain)
                narrator = ep.Narrator(ask, who, chain.fingerprint, root / "explain" / "cache")
        try:
            expl["text"] = narrator(expl)
        except WouldCost as exc:  # $0 is a hard stop
            typer.echo(f"hard stop ($0 only): {exc}", err=True)
            raise typer.Exit(1) from exc
    if as_json:
        typer.echo(jsonlib.dumps(expl, indent=2))
        return
    typer.echo(
        f"repo {rid} {row['score_version']} cut {row['cut'][:10]}: fragility "
        f"{row['fragility']}, criticality {row['criticality']}, risk {row['risk']} "
        f"(coverage {row['coverage']:.0%}; {row['note']})"
    )
    if expl is None:
        for c in row["components"]:
            sub = "n/a" if c["sub"] is None else f"{c['sub']:.2f}"
            typer.echo(f"  {c['name']:<18} w={c['weight']:.2f} sub={sub}  {c['reason']}")
        return
    reasons = {c["name"]: c["reason"] for c in row["components"]}
    for d in expl["drivers"]:
        if not d["available"]:
            typer.echo(f"  {d['name']:<18} n/a                      {reasons[d['name']]}")
            continue
        cf = d["counterfactual"] or {}
        need = "" if cf.get("needed_sub") is None else f" needs <= {cf['needed_sub']:.4f}"
        if not cf.get("reachable"):
            need = " cannot leave the top decile alone"
        typer.echo(
            f"  {d['name']:<18} sub={d['sub']:.2f} share={d['share'] or 0:.1%}{need}  "
            f"{reasons[d['name']]}"
        )
    t = expl["text"]
    typer.echo(f"\n{' '.join(t['sentences'])}\n({t['source']}; {t['detail']})")


@score_app.command("inputs")
def score_inputs(
    warehouse: Path = typer.Option(WAREHOUSE, help="Warehouse DuckDB file."),
    out: Path = typer.Option(OUT / "score-inputs.duckdb", help="Output DuckDB file."),
) -> None:
    """Write the package mapping and OSV advisories the backtest reads (ADR-091)."""
    counts = signals.export_inputs(warehouse, out)
    for table, n in counts.items():
        typer.echo(f"{table}: {n:,} rows")
    typer.echo(f"wrote {out} ({out.stat().st_size:,} bytes)")


@score_app.command("backtest")
def score_backtest(
    incident: list[str] = typer.Option(None, help="Incident id(s); default all."),
    months_before: int = typer.Option(
        0, help="Monthly trajectory points before the incident cut (each needs its own window)."
    ),
    rollup: Path = typer.Option(ROLLUP, help="Rollup DuckDB file or directory of Parquet."),
    warehouse: Path = typer.Option(WAREHOUSE, help="Warehouse DuckDB file (names, OSV)."),
    out: Path = typer.Option(
        None, help="Output JSON (default backtest.json, v2 backtest-v2.json)."
    ),
    report: Path = typer.Option(
        None, help="Markdown report (default docs/backtest.md, v2 docs/backtest-v2.md)."
    ),
    version: str = typer.Option(
        "v1", help="v1: config/incidents.yml. v2: every labelled repo-level incident (ADR-096)."
    ),
) -> None:
    """Point-in-time backtest; misses are reported. v1 scores config/incidents.yml; v2 every
    repository-level incident of the Incident Atlas (fct_incident_label)."""
    # Direct calls (the profile fallback) leave unset options as Typer defaults, not values.
    version = version if isinstance(version, str) else "v1"
    out = out if isinstance(out, Path) else None
    report = report if isinstance(report, Path) else None
    if version not in ("v1", "v2"):
        raise typer.BadParameter("--version is v1 or v2")
    if version == "v2":
        _backtest_v2(rollup, warehouse, out or OUT / "backtest-v2.json", report)
        return
    out = out or OUT / "backtest.json"
    report = report or DOCS_DIR / "backtest.md"
    incs = bt.load_incidents()
    if incident:
        incs = [i for i in incs if i.id in incident]
    inp = signals.open_inputs(rollup, warehouse)
    try:
        res = bt.run(inp, incs, months_before)
    finally:
        inp.close()
    bt.write(res, out, None if incident else report)  # a subset never overwrites it
    for i in res["incidents"]:
        typer.echo(f"{i['id']:<14} cut {i['cut'][:10]}  {i['outcome']}")
    leaks = [
        p for i in res["incidents"] for p in i["points"] if p["leakage_check"] not in (None, "pass")
    ]
    if leaks:
        typer.echo(f"leakage check failed at {len(leaks)} point(s)", err=True)
        raise typer.Exit(1)


def _backtest_v2(rollup: Path, warehouse: Path, out: Path, report: Path | None) -> None:
    from keystone.score import backtest_v2 as bt2

    inp = signals.open_inputs(rollup, warehouse)
    try:
        res = bt2.run(inp, bt2.load(inp))
    finally:
        inp.close()
    bt2.write(res, out, report or DOCS_DIR / "backtest-v2.md")
    for cls, s in res["evaluation"]["per_class"].items():
        typer.echo(
            f"{cls:<20} incidents {s['incidents']:>4}  scored {s['scored']:>4}  "
            f"flagged {s['flagged']:>4}  interval {s['interval_95']}"
        )
    leaks = [i for i in res["incidents"] if i.get("leakage_check") not in (None, "pass")]
    if leaks:
        typer.echo(f"leakage check failed for {len(leaks)} incident(s)", err=True)
        raise typer.Exit(1)
