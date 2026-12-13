"""`keystone atlas ...`: label OSV incidents and evaluate the labeller (F2, ADR-096).

Without a language-model key both commands skip cleanly (exit 0) and say so: no label is ever
invented. Kept out of cli.py (one `add_typer` line there).
"""

from datetime import UTC, datetime
from pathlib import Path

import typer

from keystone.atlas import evals
from keystone.atlas import label as lb
from keystone.atlas import run as ar
from keystone.paths import DATA_DIR, DOCS_DIR

atlas_app = typer.Typer(no_args_is_help=True, help="Incident Atlas: labelled OSV incidents.")

WAREHOUSE = DATA_DIR / "warehouse" / "keystone.duckdb"


def _labeller(root: Path) -> ar.Labeller | None:
    from keystone.llm.chain import Chain

    chain = Chain(ar.FEATURE, root)
    if not chain.cfg.feature(ar.FEATURE).enabled:
        typer.echo("incident_label is switched off in config/llm.yml: skipped")
        return None
    if not chain.configured():
        typer.echo("no language-model key is set (GROQ_API_KEY, OPENROUTER_API_KEY): skipped")
        return None
    return ar.Labeller(chain)


def _records(pairs: list[tuple[str, str]], zips: list[Path] | None) -> dict[str, ar.Record]:
    if zips:
        return ar.zip_records(zips, {v for v, _ in pairs})
    return ar.bucket_records(pairs)


def _report(res: ar.RunResult) -> None:
    labelled = sum(r.outcome == "labelled" for r in res.rows)
    typer.echo(
        f"{len(res.rows)} advisories decided ({labelled} labelled, "
        f"{len(res.rows) - labelled} unlabelled) -> {res.dest or 'nothing written'}"
    )
    if res.skipped_no_record:
        typer.echo(f"{len(res.skipped_no_record)} record(s) unusable (no modified time): skipped")
    if res.stopped:
        typer.echo(f"stopped early: {res.stopped}")


@atlas_app.command("label")
def atlas_label(
    root: Path = typer.Option(DATA_DIR, help="Data root (silver/atlas, llm/ ledger)."),
    warehouse: Path = typer.Option(WAREHOUSE, help="Warehouse DuckDB file (fct_vuln, mapping)."),
    limit: int = typer.Option(30, help="Advisories to label this run (two requests each)."),
    zip_: list[Path] = typer.Option(
        None, "--zip", help="Local OSV all.zip(s) instead of the bucket."
    ),
) -> None:
    """Label the next candidate advisories; decisions go to silver/atlas/incident_labels."""
    ar.ensure_labels(root)
    labeller = _labeller(root)
    if labeller is None:
        return
    if not warehouse.is_file():
        raise typer.BadParameter(f"{warehouse} is missing: run `keystone warehouse build` first")
    todo = ar.pending(ar.candidates(warehouse), ar.decided(root))[: max(limit, 0)]
    typer.echo(f"{len(todo)} candidate(s) to label this run")
    recs = _records([(c.vuln_id, c.ecosystem) for c in todo], zip_)
    missing = [c.vuln_id for c in todo if c.vuln_id not in recs]
    if missing:
        typer.echo(f"{len(missing)} record(s) not found in OSV: skipped")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    _report(
        ar.label_records(
            labeller, [recs[c.vuln_id] for c in todo if c.vuln_id in recs], root, stamp
        )
    )


@atlas_app.command("eval")
def atlas_eval(
    root: Path = typer.Option(DATA_DIR, help="Data root (silver/atlas, llm/ ledger)."),
    gold: Path = typer.Option(evals.GOLD, help="Gold set YAML."),
    zip_: list[Path] = typer.Option(
        None, "--zip", help="Local OSV all.zip(s) instead of the bucket."
    ),
    label_missing: bool = typer.Option(
        True, help="Label gold advisories without a decision first (needs a key)."
    ),
    out: Path = typer.Option(DATA_DIR / "atlas" / "eval.json", help="Output JSON."),
    report: Path = typer.Option(DOCS_DIR / "incident-atlas.md", help="Markdown report."),
) -> None:
    """Measure the labeller against the gold set; every figure is published as measured."""
    meta, items = evals.load_gold(gold)
    ar.ensure_labels(root)
    if label_missing:
        labeller = _labeller(root)
        if labeller is not None:
            done = {
                r["vuln_id"]
                for r in ar.read_labels(root)
                if r["prompt_version"] == lb.PROMPT_VERSION
            }
            pairs = [(g.vuln_id, g.ecosystem) for g in items if g.vuln_id not in done]
            recs = _records(pairs, zip_)
            stamp = "gold-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            _report(
                ar.label_records(labeller, [recs[v] for v, _ in pairs if v in recs], root, stamp)
            )
    ev = evals.evaluate(items, ar.read_labels(root))
    if not ev["judged"]:
        typer.echo("no gold advisory has a decision yet: nothing measured, report not written")
        return
    evals.write(ev, meta, out, report)
    typer.echo(
        f"judged {ev['judged']} of {ev['gold_items']}; abstain rate {ev['abstain_rate']}; "
        f"kappa between models {ev['kappa_between_models']} -> {out}, {report}"
    )
