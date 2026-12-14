"""`keystone oncall`: triage a failed job (ADR-099). Kept out of cli.py (one `add_typer` line).

- `stage` runs in a failed job's `if: failure()` step and prints the failing stage as one
  `oncall-stage:` line, so the triage job (which has no data directory) reads it from the log.
- `triage` writes the markdown note. It always exits 0 once the note is written: a triage
  problem must never hide or replace the failure being triaged.
- `eval` runs `evals/oncall/cases.yml` with mocked models and writes the report.
"""

import dataclasses
import json
import os
from pathlib import Path

import typer

from keystone.oncall import catalog as catmod
from keystone.oncall import evaluate
from keystone.oncall import triage as tri
from keystone.paths import DATA_DIR

oncall_app = typer.Typer(no_args_is_help=True, help="On-call copilot: triage failed jobs.")


@oncall_app.command("stage")
def oncall_stage(
    run_log: Path = typer.Option(DATA_DIR / "telemetry" / "runs.jsonl", help="runs.jsonl"),
    run_id: str = typer.Option("", envvar="KEYSTONE_RUN_ID", help="Pipeline run id."),
) -> None:
    """Print the failing stage of this run as `oncall-stage: {json}` (nothing if none)."""
    facts = tri.stage_from_run_log(run_log, run_id)
    if facts is not None:
        typer.echo(f"oncall-stage: {json.dumps(facts.__dict__, sort_keys=True)}")


@oncall_app.command("triage")
def oncall_triage(
    log: Path = typer.Option(..., exists=True, dir_okay=False, help="Masked Actions job log."),
    run_log: Path | None = typer.Option(
        None, help="runs.jsonl or a data root; default: the log's oncall-stage line."
    ),
    run_id: str = typer.Option("", envvar="KEYSTONE_RUN_ID", help="Pipeline run id."),
    job: str = typer.Option("", help="Job name for the note's heading."),
    out: Path | None = typer.Option(None, help="Write the note here (default: stdout)."),
    model: bool = typer.Option(True, help="Ask the free chain when no signature matches."),
    root: Path = typer.Option(DATA_DIR, help="Data root for the model ledger."),
) -> None:
    """Classify a failed job against config/oncall_causes.yml; print a markdown note."""
    text = log.read_text("utf-8", errors="replace")
    stage = (
        tri.stage_from_run_log(run_log, run_id) if run_log is not None else None
    ) or tri.stage_from_log(text)
    chain = None
    if model:
        from keystone.llm.chain import Chain

        c = Chain("oncall", root)
        chain = c if c.configured() else None
    result = tri.triage(text, stage=stage, chain=chain)
    if chain is None and result.method == "none" and result.note_reason.endswith("not asked"):
        reason = "no signature matched; no model key set, so no model was asked"
        result = dataclasses.replace(result, note_reason=reason)
    note = tri.render(result, job)
    if out is None:
        typer.echo(note)
    else:
        out.write_text(note, "utf-8")
    typer.echo(f"cause={result.cause} method={result.method}", err=True)


@oncall_app.command("eval")
def oncall_eval(
    eval_dir: Path = typer.Option(evaluate.EVAL_DIR, help="Folder holding cases.yml."),
    write: bool = typer.Option(True, help="Write report.md and report.json there."),
) -> None:
    """Run the on-call eval (code path, mocked models) and write its report."""
    summary = evaluate.summarise(evaluate.run(eval_dir, catmod.default()))
    md = evaluate.report(summary)
    if write:
        (eval_dir / "report.json").write_text(
            json.dumps(summary, indent=1, sort_keys=True) + "\n", "utf-8", newline="\n"
        )
        (eval_dir / "report.md").write_text(md, "utf-8", newline="\n")
    typer.echo(md)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as fh:
            fh.write(md)
