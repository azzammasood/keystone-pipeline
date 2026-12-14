"""`keystone parse triage-drift` and `keystone parse chaos-eval` (F6, ADR-100)."""

from datetime import UTC, datetime
from pathlib import Path

import typer

from keystone.fetch.manifest import FileRecord
from keystone.parsers import drift as driftmod
from keystone.parsers.aliases import ALIASES_PATH, load_aliases
from keystone.parsers.parquet import GhArchiveSink
from keystone.parsers.triage import (
    DEFAULT_MIN_EVENTS,
    BranchRefused,
    Classifier,
    HourInput,
    NoModel,
    branch,
    chain_classifier,
    learn,
    triage,
    write,
)
from keystone.paths import DATA_DIR, REPO_ROOT
from keystone.sources import gharchive as gha
from keystone.sources import load_sources

FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "gharchive"


def _local(sink: GhArchiveSink, path: Path) -> HourInput:
    """A local hour file; its own SHA-256 stands in for the manifest's (as `parse files`)."""
    name = path.name.removesuffix(".json.gz")
    day, _, h = name.rpartition("-")
    hour = datetime.fromisoformat(day).replace(hour=int(h), tzinfo=UTC)
    rec = FileRecord(
        url=gha.hour_url(sink.cfg, hour),
        source=gha.SOURCE,
        fetched_at=datetime.fromtimestamp(path.stat().st_mtime, UTC),
        status="new",
        hour=hour,
        sha256=gha.sha256_file(path),
    )
    return HourInput(name, path, sink.context(rec))


def fixture_hours(sink: GhArchiveSink, folder: Path = FIXTURE_DIR) -> list[HourInput]:
    return [_local(sink, p) for p in sorted(folder.glob("*.json.gz"))]


def triage_drift(
    start: str = typer.Option(..., help="First hour or day, UTC."),
    end: str | None = typer.Option(None, help="Exclusive end, UTC. Default: start + 1 day."),
    files: list[Path] = typer.Option(
        [], "--file", help="Local hour files (YYYY-MM-DD-H.json.gz) instead of kept hours."
    ),
    min_events: int = typer.Option(
        DEFAULT_MIN_EVENTS, help="Events of a type an hour needs before a missing path counts."
    ),
    no_model: bool = typer.Option(False, help="Code's rules only; no language model."),
    apply_additive: bool = typer.Option(
        False, help="Learn additive, unread findings into the drift registry (as learn-drift)."
    ),
    branch_name: str | None = typer.Option(
        None, "--branch", help="Commit the reviewed change to this new git branch (never main)."
    ),
    out: Path | None = typer.Option(None, help="Report folder. Default: data/quality/..."),
) -> None:
    """Triage drift over kept hours: a model labels findings (paths and types only), code
    learns additions, gates aliases (no-regression re-parse) and checks era breaks."""
    from keystone.cli import _kept_hours, _sink

    sink = _sink(load_sources().gharchive)
    registry = driftmod.load_registry()
    aliases = load_aliases()
    if files:
        run = [_local(sink, p) for p in files]
    else:
        run = [HourInput(p.name.removesuffix(".json.gz"), p, sink.context(r))
               for p, r in _kept_hours(start, end)]  # fmt: skip
    if not run:
        raise typer.Exit(1)
    classifier: Classifier | None = None
    name = "none"
    if not no_model:
        try:
            classifier = chain_classifier(DATA_DIR)
            name = "chain"
        except NoModel as exc:
            typer.echo(f"no model: {exc}; code's rules only", err=True)
    report = triage(
        run,
        fixture_hours(sink),
        registry,
        sink.hasher,
        classifier=classifier,
        classifier_name=name,
        base_aliases=aliases,
        min_events=min_events,
    )
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    folder = write(report, out or DATA_DIR / "quality" / "drift-triage" / stamp)
    counts: dict[str, int] = {}
    for d in report.decisions:
        counts[d.action] = counts.get(d.action, 0) + 1
    typer.echo(
        f"{len(run)} hours, {len(report.findings)} findings "
        + " ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        + f", aliases accepted {len(report.accepted)}/{len(report.aliases)}; report {folder}"
    )
    if branch_name and report.needs_review:
        try:
            made = branch(
                report,
                REPO_ROOT,
                branch_name,
                registry=driftmod.load_registry(),
                registry_path=driftmod.REGISTRY_PATH,
                aliases=aliases,
                aliases_path=ALIASES_PATH,
                stamp=stamp,
            )
        except BranchRefused as exc:
            typer.echo(f"no branch: {exc}", err=True)
            raise typer.Exit(2) from exc
        typer.echo(f"reviewed change committed on branch {made}; open a PR to merge it")
    elif report.needs_review:
        typer.echo("needs review: rerun with --branch NAME to write the change to a branch")
    if apply_additive and report.by_action("learn"):
        added = learn(report, registry)
        driftmod.save_registry(registry)
        typer.echo(f"learned {added} additive entries into {driftmod.REGISTRY_PATH.name}")


def chaos_eval(
    out: Path = typer.Option(REPO_ROOT / "evals" / "drift" / "results.json", help="Results."),
) -> None:
    """Synthetic renames, moves and removals on the fixture hours, with mocked models."""
    from keystone.cli import _sink
    from keystone.parsers import chaos

    sink = _sink(load_sources().gharchive)
    fixtures = {h.name: h for h in fixture_hours(sink)}
    result = chaos.run_eval(fixtures, driftmod.load_registry(), sink.hasher)
    chaos.dump(result, out)
    for line in chaos.summary(result):
        typer.echo(line)
