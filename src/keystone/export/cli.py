"""`keystone export site`: the site exports in the versioned envelope (Phase 10, ADR-060).

Kept out of cli.py (one `add_typer` line there).
"""

from pathlib import Path

import typer

from keystone import __version__
from keystone.export import site
from keystone.paths import DATA_DIR, METADATA_DIR
from keystone.telemetry.runlog import Stage

export_app = typer.Typer(no_args_is_help=True, help="Site exports in the envelope (Phase 10).")


@export_app.command("site")
def export_site(
    out: Path = typer.Option(site.OUT, help="Output directory."),
    root: Path = typer.Option(DATA_DIR, help="Data directory (telemetry/ holds the run log)."),
    score_dir: Path = typer.Option(site.SCORE_DIR, help="`keystone score` output directory."),
    warehouse: Path = typer.Option(site.WAREHOUSE, help="Warehouse DuckDB (names, packages)."),
    metrics: Path = typer.Option(site.METRICS, help="pipeline_metrics.json."),
    metadata_dir: Path = typer.Option(METADATA_DIR, help="Static metadata export directory."),
    previous_pages: Path = typer.Option(
        site.PREVIOUS_PAGES, help="Last published project_pages.json (movement; optional)."
    ),
) -> None:
    """Radar, project pages, backtests, benchmarks, pipeline_metrics.json and the metadata
    export, each validated by its JSON Schema, plus index.json with checksums. Explanations
    are worded by the free model chain (feature `explain`) when a key is set, else by the
    template (ADR-098)."""
    from keystone.lineage import datasets as lds
    from keystone.llm.chain import Chain, WouldCost
    from keystone.score import explain_prose as ep

    chain = Chain("explain", root)
    narrator = ep.Narrator()
    if not chain.cfg.feature("explain").enabled:
        narrator.skip_reason = "the explainer is switched off in config/llm.yml"
    elif not chain.configured():
        narrator.skip_reason = "no language-model key is set (GROQ_API_KEY, OPENROUTER_API_KEY)"
    else:
        ask, who = ep.chain_ask(chain)
        narrator = ep.Narrator(ask, who, chain.fingerprint, root / "explain" / "cache")

    with Stage(
        root,
        "export",
        "keystone",
        __version__,
        inputs=lds.site_inputs(),
        outputs=lds.site_outputs(),
    ) as st:
        try:
            index = site.build(
                out,
                root=root,
                score_dir=score_dir,
                warehouse=warehouse,
                metrics=metrics,
                metadata_dir=metadata_dir,
                previous_pages=previous_pages,
                narrator=narrator,
            )
        except WouldCost as exc:  # $0 is a hard stop: fail the stage loudly
            typer.echo(f"hard stop ($0 only): {exc}", err=True)
            raise typer.Exit(1) from exc
        if narrator.models:  # credited in engines[] only when a model text was published
            st.detail["services"] = {
                **st.detail.get("services", {}),
                "keystone-llm": narrator.models[-1],
            }
        st.detail["explain"] = {
            "model_texts": len(narrator.models),
            "requests": chain.requests,
        }
        st.records_out = len(index)
        st.bytes_out = sum(r["bytes"] for r in index)
    for r in index:
        typer.echo(f"{r['path']:<34} {r['bytes']:>9} B  schema={r['schema']}")
    typer.echo(f"{len(index)} files validated -> {out}")


@export_app.command("querypack")
def export_querypack(
    out: Path = typer.Option(site.OUT / "querypack", help="Output directory."),
    root: Path = typer.Option(DATA_DIR, help="Data directory (run log)."),
    warehouse: Path = typer.Option(site.WAREHOUSE, help="Warehouse DuckDB."),
    radar: Path = typer.Option(site.OUT / "radar.json", help="Radar export (optional)."),
) -> None:
    """The public marts as small Parquet files plus querypack.json (ADR-094); fails over the
    size budget. Run after `keystone export site`, then `keystone export site` re-indexes."""
    from keystone.export import envelope, querypack

    with Stage(root, "export-querypack", "keystone", __version__) as st:
        doc = querypack.build(warehouse, out, produced=envelope.recorded_profile(root), radar=radar)
        st.records_out = sum(r["rows"] for r in doc["rows"])
        st.bytes_out = sum(r["bytes"] for r in doc["rows"])
        site.write_index(out.parent, envelope.recorded_profile(root))
    for r in doc["rows"]:
        typer.echo(f"{r['table']:<28} {r['rows']:>10} rows {r['bytes']:>11} B")
    total = sum(r["bytes"] for r in doc["rows"])
    typer.echo(f"query pack: {total} bytes of {querypack.MAX_BYTES} -> {out}")
