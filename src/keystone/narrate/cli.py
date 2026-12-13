"""`keystone narrate brief`: the weekly risk brief (Phase 10, ADR-061).

Kept out of cli.py (one `add_typer` line there).
"""

from collections.abc import Callable
from pathlib import Path

import typer

from keystone import __version__
from keystone.export import envelope, site
from keystone.llm.chain import Chain, WouldCost
from keystone.narrate import brief
from keystone.paths import DATA_DIR
from keystone.telemetry.runlog import Stage

narrate_app = typer.Typer(no_args_is_help=True, help="Weekly risk brief (Phase 10).")


@narrate_app.command("brief")
def narrate_brief(
    site_dir: Path = typer.Option(site.OUT, "--site", help="`keystone export site` output."),
    root: Path = typer.Option(DATA_DIR, help="Data directory (run log, LLM ledger)."),
    cache_dir: Path = typer.Option(DATA_DIR / "narrate" / "cache", help="Answer cache."),
) -> None:
    """Write brief.json from the exported facts and re-index the site directory. Skipped (and
    said so in the file) without GROQ_API_KEY or OPENROUTER_API_KEY, or with the feature off."""
    chain = Chain("brief", root)
    ask: brief.Ask | None = None
    answered_by: Callable[[], str | None] = lambda: None  # noqa: E731
    skip = ""
    if not chain.cfg.feature("brief").enabled:
        skip = "the brief is switched off in config/llm.yml"
    elif not chain.configured():
        skip = "no language-model key is set (GROQ_API_KEY, OPENROUTER_API_KEY)"
    else:
        ask, answered_by = brief.chain_ask(chain)
    with Stage(root, "narrate", "keystone", __version__) as st:
        try:
            row = brief.write_brief(
                site_dir,
                cache_dir,
                root=root,
                model=chain.fingerprint,
                ask=ask,
                skip_reason=skip,
                answered_by=answered_by,
            )
        except WouldCost as exc:  # $0 is a hard stop: fail the stage loudly
            typer.echo(f"hard stop ($0 only): {exc}", err=True)
            raise typer.Exit(1) from exc
        who = answered_by()
        if who:  # the model is credited in engines[] only when it answered
            st.rec.service, st.rec.version = "keystone-llm", who
        st.detail["outcome"] = row["outcome"]
        st.detail["requests"] = chain.requests
        st.records_out = 1 if row["text"] else 0
        site.write_index(site_dir, envelope.recorded_profile(root))
    typer.echo(
        f"brief {row['week']}: {row['outcome']} ({row['detail']}); requests={chain.requests}"
    )
    if row["text"]:
        typer.echo(row["text"])
