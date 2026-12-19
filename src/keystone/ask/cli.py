"""`keystone ask`, `ask-check`, `ask-eval` (F3, ADR-097) and `ask-prepare` (ADR-106).

Kept out of cli.py: one `register(app)` line there.
"""

import json
import tempfile
from pathlib import Path

import typer

from keystone.paths import DATA_DIR, REPO_ROOT

PACK = DATA_DIR / "publish" / "site" / "querypack"  # where `keystone export querypack` writes


def _fail(msg: str, code: int = 1) -> None:
    typer.echo(msg, err=True)
    raise typer.Exit(code)


def ask_command(
    question: str = typer.Argument(..., help="A question about the query pack."),
    pack: Path = typer.Option(PACK, help="Query pack directory (querypack.json)."),
    root: Path = typer.Option(DATA_DIR, help="Data directory (llm/ ledger)."),
    as_json: bool = typer.Option(False, "--json", help="The whole result, with the trace."),
    trace: bool = typer.Option(False, "--trace", help="Print models, tokens and latency."),
) -> None:
    """Ask the radar: one checked SELECT over the query pack, or a refusal with the reason."""
    from keystone.ask import engine
    from keystone.llm.chain import Chain

    try:
        p = engine.Pack.open(pack)
    except engine.PackError as exc:
        _fail(str(exc))
        return
    chain = Chain("ask", root)
    res = engine.ask(
        question,
        p,
        engine.ChainPlanner(chain),
        engine.ChainNarrator(chain),
        engine.ChainScreener(root),
    )
    if as_json:
        typer.echo(json.dumps(res.to_dict(), indent=2, default=str))
    else:
        typer.echo(f"[{res.status}] query pack as of {res.as_of}")
        typer.echo(res.text)
        if res.rows:
            typer.echo("")
            typer.echo(" | ".join(res.columns))
            for r in res.rows[: engine.SHOW_ROWS]:
                typer.echo(" | ".join(engine._show(v) for v in r))
            more = len(res.rows) - engine.SHOW_ROWS
            if more > 0:
                typer.echo(f"... {more} more rows")
            typer.echo(f"chart: {res.chart}")
        if res.sql:
            typer.echo(f"sql: {res.sql}")
        if trace:
            for s in res.trace:
                who = f" {s.provider}/{s.model}" if s.model else ""
                typer.echo(
                    f"trace {s.step}: {s.outcome}{who} {s.tokens} tokens {s.latency_ms} ms"
                    + (f" ({s.detail})" if s.detail else "")
                )
    if res.status == "unavailable":
        raise typer.Exit(2)


def ask_check_command(
    pack: Path | None = typer.Option(None, help="Also check this pack's querypack.json."),
) -> None:
    """Fail when the semantic layer (config/ask.yml + catalog + glossary) and the pack disagree."""
    from keystone.ask import semantic

    manifest = semantic.read_manifest(pack) if pack is not None else None
    problems = semantic.disagreements(manifest)
    for p in problems:
        typer.echo(f"semantic layer: {p}", err=True)
    if problems:
        raise typer.Exit(1)
    what = f"the pack at {pack}" if pack else "keystone.export.querypack"
    typer.echo(f"semantic layer agrees with {what}, the catalog and the glossary")


def ask_eval_command(
    golden: Path = typer.Option(REPO_ROOT / "evals" / "ask" / "golden.yml", help="Golden set."),
    pack: Path | None = typer.Option(None, help="Query pack; default: build the fixture pack."),
    replay: Path | None = typer.Option(
        None, help="Recorded planner outputs (no model is asked); e.g. evals/ask/fixture/plans.yml."
    ),
    root: Path = typer.Option(DATA_DIR, help="Data directory (llm/ ledger)."),
    out: Path | None = typer.Option(None, help="Write the scored items as JSON lines here."),
) -> None:
    """Score the golden set: outcomes, and result rows against reference_sql (not SQL text)."""
    from keystone.ask import engine, evalset

    items = evalset.load_golden(golden)
    with tempfile.TemporaryDirectory() as tmp:
        where = pack if pack is not None else evalset.build_fixture_pack(Path(tmp))
        p = engine.Pack.open(where)
        planner: engine.Planner
        narrator: engine.Narrator
        screener: engine.Screener
        if replay is not None:
            planner = engine.ReplayPlanner(evalset.load_plans(replay, items))
            narrator, screener = engine.NoNarrator(), engine.NoScreener()
        else:
            from keystone.llm.chain import Chain

            chain = Chain("ask", root)
            planner, narrator = engine.ChainPlanner(chain), engine.ChainNarrator(chain)
            screener = engine.ChainScreener(root)
        scored = evalset.score(items, p, planner, narrator, screener)
        p.con.close()
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("".join(json.dumps(s.__dict__) + "\n" for s in scored), "utf-8")
    for s in scored:
        if not s.passed:
            typer.echo(f"FAIL {s.id} [{s.expect} -> {s.got}] {s.phrasing!r}: {s.detail}")
    passed = sum(s.passed for s in scored)
    typer.echo(
        f"ask golden set: {passed} of {len(scored)} phrasings passed "
        f"({len(items)} items, {'replayed plans' if replay else 'live chain'})"
    )
    if passed != len(scored):
        raise typer.Exit(1)


def ask_prepare_command(
    pack: Path = typer.Option(PACK, help="Query pack directory (querypack.json)."),
    root: Path = typer.Option(DATA_DIR, help="Data directory (llm/ ledger, run log)."),
    site_dir: Path = typer.Option(
        DATA_DIR / "publish" / "site", help="Site export folder: ask_prepared.json goes here."
    ),
) -> None:
    """Answer the example questions on the real pack; publish only checked answers."""
    from keystone.ask import engine, prepared
    from keystone.export import envelope, site
    from keystone.llm.chain import Chain

    try:
        p = engine.Pack.open(pack)
    except engine.PackError as exc:
        _fail(str(exc))
        return
    chain = Chain("ask", root)
    rows = prepared.prepare(
        prepared.load(),
        p,
        engine.ChainPlanner(chain),
        engine.ChainNarrator(chain),
        engine.ChainScreener(root),
    )
    produced = envelope.recorded_profile(root)
    doc = envelope.wrap(
        "ask_prepared",
        prepared.VERSION,
        rows,
        produced=produced,
        sources=site.SCORE_SOURCES,
        level="package",
        status=prepared.status(rows),
        limitations=prepared.LIMITATIONS,
    )
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "ask_prepared.json").write_text(prepared.dumps(doc), "utf-8")
    if (site_dir / "index.json").exists():
        site.write_index(site_dir, produced)
    for r in rows:
        typer.echo(f"{r['id']}: {r['status']} -> {r['source']} (verified {r['verified']})")


def ask_context_command(
    pack: Path = typer.Option(PACK, help="Query pack directory (querypack.json)."),
    root: Path = typer.Option(DATA_DIR, help="Data directory (run log)."),
    site_dir: Path = typer.Option(
        DATA_DIR / "publish" / "site", help="Site export folder: ask_context.json goes here."
    ),
) -> None:
    """The prompts, semantic layer, rules and patterns the site's Worker and browser share."""
    from keystone.ask import engine, web
    from keystone.export import envelope, site

    try:
        p = engine.Pack.open(pack)
    except engine.PackError as exc:
        _fail(str(exc))
        return
    produced = envelope.recorded_profile(root)
    doc = envelope.wrap(
        "ask_context",
        web.VERSION,
        [web.context(p)],
        produced=produced,
        sources=site.SCORE_SOURCES,
        level="package",
        status=("ok", f"query pack as of {p.layer.as_of}"),
    )
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "ask_context.json").write_text(json.dumps(doc, indent=1) + "\n", "utf-8")
    if (site_dir / "index.json").exists():
        site.write_index(site_dir, produced)
    typer.echo(f"ask_context.json: {len(p.layer.tables)} tables, as of {p.layer.as_of}")


def register(app: typer.Typer) -> None:
    app.command("ask")(ask_command)
    app.command("ask-check")(ask_check_command)
    app.command("ask-eval")(ask_eval_command)
    app.command("ask-prepare")(ask_prepare_command)
    app.command("ask-context")(ask_context_command)
