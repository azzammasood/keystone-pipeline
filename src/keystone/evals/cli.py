# ruff: noqa: B008  (Typer options as defaults, as in the other cli.py modules)
"""`keystone eval`: golden-set runs, the weekly probe, landing the ledger, health (ADR-101).

Kept out of cli.py (one `add_typer` line there). `run` and `probe` exit 0 with a message when
there is nothing to do (no suite with items, no provider key), so a schedule never fails for
that; a WouldCost is a hard stop and exits 1.
"""

import json
import os
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import typer

from keystone import __version__
from keystone.evals import golden, health, land
from keystone.evals.probe import FEATURE as PROBE_FEATURE
from keystone.evals.probe import run_probe
from keystone.evals.runner import (
    EVAL_ITEM_SCHEMA,
    RunResult,
    Slice,
    ensure_eval_items,
    run_id,
    run_items,
    write_eval_rows,
)
from keystone.lineage import naming
from keystone.lineage.datasets import _cols
from keystone.lineage.emit import Ds
from keystone.llm import config as llm_config
from keystone.llm.chain import Chain, WouldCost
from keystone.paths import DATA_DIR
from keystone.telemetry.runlog import Stage

eval_app = typer.Typer(no_args_is_help=True, help="Evals and language-model telemetry.")
RUN_FEATURE = "eval"


def _golden_ds(suite: golden.Suite) -> list[Ds]:
    return [Ds(*naming.silver(f)) for f in suite.files]


def _items_ds() -> Ds:
    return Ds(*naming.silver("silver/llm/eval_items"), columns=_cols(EVAL_ITEM_SCHEMA))


def _report(name: str, res: RunResult) -> None:
    counts: dict[str, int] = {}
    for r in res.rows:
        counts[r.status] = counts.get(r.status, 0) + 1
    summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "no rows"
    typer.echo(f"suite {name}: {summary}" + (f" (stopped: {res.stopped})" if res.stopped else ""))


def _save(root: Path, suite: golden.Suite, res: RunResult, slice_name: Slice, rid: str) -> None:
    if not res.rows:
        return
    stamp = res.rows[0].run_at.strftime("%Y%m%dT%H%M%S")
    dest = write_eval_rows(res.rows, root, f"{stamp}-{suite.name}-{slice_name}-{rid[:8]}")
    typer.echo(f"wrote {len(res.rows)} rows -> {dest}")


@eval_app.command("list")
def eval_list(
    examples: bool = typer.Option(False, "--examples", help="Include `_` example suites."),
) -> None:
    """Suites, their item counts and floors."""
    for name in golden.suite_names(include_examples=examples):
        s = golden.load_suite(name)
        variants = sum(len(i.variants()) for i in s.items)
        typer.echo(f"{name}: {len(s.items)} items, {variants} variants, floor {s.config.floor}")


@eval_app.command("run")
def eval_run(
    suite: list[str] = typer.Option([], "--suite", help="Suite name (repeatable)."),
    all_suites: bool = typer.Option(False, "--all", help="Every suite except `_` examples."),
    slice_name: str = typer.Option("full", "--slice", help="full, or daily (one seventh)."),
    day: str = typer.Option("", "--date", help="UTC date that picks the daily slice."),
    root: Path = typer.Option(DATA_DIR, help="Data directory (llm/ ledger and cache, silver/)."),
) -> None:
    """Golden items through each suite's scorer; one Parquet file of eval rows per suite."""
    if slice_name not in ("full", "daily"):
        raise typer.BadParameter("--slice is full or daily")
    sl: Slice = "daily" if slice_name == "daily" else "full"
    names = list(suite) or (golden.suite_names() if all_suites else [])
    if not names:
        typer.echo("no suite named and no suite under evals/ (examples aside): nothing to run")
        return
    on = date.fromisoformat(day) if day else datetime.now(UTC).date()
    chain = Chain(RUN_FEATURE, root)
    if not chain.configured():
        typer.echo("no provider key is set (GROQ_API_KEY, OPENROUTER_API_KEY): evals skipped")
        return
    rid = run_id()
    ensure_eval_items(root)
    for name in names:
        s = golden.load_suite(name)
        items = golden.daily_slice(s.items, on) if sl == "daily" else list(s.items)
        if not items:
            typer.echo(f"suite {name}: no items in this slice ({on}): nothing to run")
            continue
        with Stage(
            root,
            "eval-run",
            "keystone-llm",
            chain.fingerprint,
            inputs=_golden_ds(s),
            outputs=[_items_ds()],
            job=f"eval-run.{name}",
        ) as st:
            try:
                res = run_items(s, s.load_scorer(), chain, items, slice_name=sl, run=rid)
            except WouldCost as exc:
                typer.echo(f"hard stop ($0 only): {exc}", err=True)
                raise typer.Exit(1) from exc
            st.records_in = len(items)
            st.records_out = len(res.rows)
            st.detail["suite"] = name
            st.detail["slice"] = sl
            st.detail["requests"] = chain.requests
            _save(root, s, res, sl, rid)
        _report(name, res)
        if res.stopped:
            break


@eval_app.command("probe")
def eval_probe(
    suite: str = typer.Option("_example", help="Suite whose first items are asked."),
    items: int = typer.Option(3, min=1, max=10, help="Items per model."),
    root: Path = typer.Option(DATA_DIR, help="Data directory."),
) -> None:
    """Weekly: the same few items through every chain model on its own, no cache."""
    cfg = llm_config.default()
    if not Chain(PROBE_FEATURE, root, cfg=cfg).configured():
        typer.echo("no provider key is set: probe skipped")
        return
    s = golden.load_suite(suite)
    if not s.items:
        typer.echo(f"suite {suite} has no items: probe skipped")
        return
    rid = run_id()
    ensure_eval_items(root)
    with Stage(
        root,
        "eval-probe",
        "keystone-llm",
        ">".join(link.model for link in cfg.chain),
        inputs=_golden_ds(s),
        outputs=[_items_ds()],
        job=f"eval-probe.{suite}",
    ) as st:
        try:
            res = run_probe(
                s,
                s.load_scorer(),
                root,
                cfg=cfg,
                env=os.environ,
                run=rid,
                now=datetime.now(UTC),
                n=items,
            )
        except WouldCost as exc:
            typer.echo(f"hard stop ($0 only): {exc}", err=True)
            raise typer.Exit(1) from exc
        st.records_out = len(res.rows)
        _save(root, s, res, "probe", rid)
    for link in cfg.chain:
        mine = [r for r in res.rows if r.model == link.model]
        counts = ", ".join(
            f"{k}={sum(r.status == k for r in mine)}" for k in ("pass", "fail", "error", "skipped")
        )
        typer.echo(f"{link.provider} {link.model}: {counts}")
    if res.stopped:
        typer.echo(f"stopped: {res.stopped}")


@eval_app.command("land")
def eval_land(
    root: Path = typer.Option(DATA_DIR, help="Data directory."),
    prefix: str = typer.Option("", help="File name prefix (the eval workflow uses `eval-`)."),
) -> None:
    """The call ledger (llm/calls/*.jsonl) as Parquet, and empty eval tables when none exist."""
    calls = Ds(*naming.silver("silver/llm/calls"), columns=_cols(land.CALL_SCHEMA))
    with Stage(
        root,
        "eval-land",
        "keystone",
        __version__,
        inputs=[Ds(*naming.silver("llm/calls"))],
        outputs=[calls],
    ) as st:
        n, bad = land.land_calls(root, prefix)
        ensure_eval_items(root)
        st.records_out = n
        st.detail["quarantined"] = bad
    typer.echo(f"landed {n} call rows, quarantined {bad} lines")


def _current_keys() -> set[tuple[str, str, int]]:
    return {
        (n, i.id, v)
        for n in golden.suite_names()
        for i in golden.load_suite(n).items
        for v in range(len(i.variants()))
    }


def _floors() -> dict[str, float]:
    return {n: golden.load_suite(n).config.floor for n in golden.suite_names()}


@eval_app.command("health")
def eval_health(
    root: Path = typer.Option(DATA_DIR, help="Data directory (silver/llm/eval_items)."),
    site_dir: Path = typer.Option(
        DATA_DIR / "publish" / "site", help="Site export folder: eval_health.json goes here."
    ),
    as_of: str = typer.Option("", help="ISO time the 7-day window ends (default: now)."),
) -> None:
    """The pooled 7-day score per suite with Wilson and bootstrap intervals, as an export."""
    from keystone.export import envelope, site

    end = datetime.fromisoformat(as_of) if as_of else datetime.now(UTC)
    if end.tzinfo is None:
        raise typer.BadParameter("--as-of needs an offset (e.g. 2026-12-13T06:00:00+00:00)")
    with Stage(
        root,
        "eval-health",
        "keystone",
        __version__,
        inputs=[_items_ds()],
        outputs=[Ds(*naming.silver("publish/site/eval_health.json"))],
    ) as st:
        rows = health.health_rows(health.load_results(root), _floors(), end)
        produced = envelope.recorded_profile(root)
        scored = [r for r in rows if r["status"] != "no_data"]
        doc = envelope.wrap(
            "eval_health",
            health.VERSION,
            rows,
            produced=produced,
            sources=health.SOURCES,
            window_start=end - timedelta(days=health.WINDOW_DAYS),
            window_end=end,
            level="package",
            status=("ok", f"{len(scored)} of {len(rows)} suites scored")
            if scored
            else ("skipped", "no scored eval rows in the window"),
            limitations=health.LIMITATIONS,
        )
        site_dir.mkdir(parents=True, exist_ok=True)
        (site_dir / "eval_health.json").write_text(json.dumps(doc, indent=1) + "\n", "utf-8")
        st.records_out = len(rows)
        if (site_dir / "index.json").exists():
            site.write_index(site_dir, produced)
    for r in rows:
        typer.echo(f"{r['suite']}: {r['status']} score={r['score']} ({r['passed']}/{r['scored']})")


@eval_app.command("notices")
def eval_notices(
    root: Path = typer.Option(DATA_DIR, help="Data directory (silver/llm/eval_items)."),
    out: Path = typer.Option(..., help="Markdown file; written empty when there is nothing."),
) -> None:
    """Below-floor scores, per-item regressions and silent probe models, for the issue."""
    results = health.load_results(root)
    body = health.notices(
        health.health_rows(results, _floors(), datetime.now(UTC)),
        health.regressions(results, _current_keys()),
        health.silent_models(results),
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(body + ("\n" if body else ""), "utf-8")
    typer.echo(f"notices: {len(body.splitlines())} lines -> {out}")
