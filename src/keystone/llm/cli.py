"""`keystone llm`: the shared chain's config and usage (ADR-094). Neither command sends a request.

Kept out of cli.py (one `add_typer` line there).
"""

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import typer

from keystone.llm import config as llm_config
from keystone.llm.ledger import Ledger, summary
from keystone.paths import DATA_DIR

llm_app = typer.Typer(no_args_is_help=True, help="Language-model chain: config and usage.")


@llm_app.command("check")
def llm_check() -> None:
    """Validate config/llm.yml and say which providers have a key (never the key itself)."""
    cfg = llm_config.load()
    for name, p in cfg.providers.items():
        state = "set" if os.environ.get(p.key_env) else "not set"
        typer.echo(f"provider {name}: {p.key_env} {state}")
    for i, link in enumerate(cfg.chain, 1):
        typer.echo(f"chain {i}: {link.provider} {link.model}")
    g = cfg.prompt_guard
    typer.echo(f"prompt guard: {g.provider} {g.model}, block at {g.block_at}")
    for name, f in cfg.features.items():
        on = "on" if f.enabled else "OFF"
        typer.echo(
            f"feature {name}: {on}, {f.tokens_per_day} tokens/day, "
            f"{f.requests_per_run} requests/run"
        )


@llm_app.command("usage")
def llm_usage(
    root: Path = typer.Option(DATA_DIR, help="Data directory (llm/ ledger)."),
    as_json: bool = typer.Option(False, "--json", help="ai[] evidence as JSON."),
) -> None:
    """Tokens used today per feature against its budget, and the ai[] evidence."""
    ledger = Ledger(root)
    if as_json:
        typer.echo(json.dumps(summary(ledger), indent=2))
        return
    cfg = llm_config.load()
    now = datetime.now(UTC)
    for name, f in cfg.features.items():
        used = ledger.tokens_today(name, now)
        typer.echo(f"{name}: {used} of {f.tokens_per_day} tokens today ({now.date()} UTC)")
