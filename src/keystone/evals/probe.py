"""The weekly probe (ADR-101): a few golden items through every chain model on its own.

The chain answers with its first working model, so a fallback that broke (a withdrawn id, a
changed response format, a key that lost access) stays invisible until the models before it
fail too. The probe asks each link alone, without the output cache, and records one eval row
per model and item with `slice = probe`; health names a model that passed nothing.
"""

from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

import httpx

from keystone.evals.golden import GoldenItem, Suite
from keystone.evals.runner import EvalItemRow, RunResult, Scorer, run_items
from keystone.llm import config as llm_config
from keystone.llm.chain import Chain

FEATURE = "eval_probe"
ITEMS = 3


def probe_items(suite: Suite, n: int = ITEMS) -> list[GoldenItem]:
    """The first n items by id: the same items every week, so weeks compare."""
    return sorted(suite.items, key=lambda i: i.id)[:n]


def run_probe(
    suite: Suite,
    scorer: Scorer,
    root: Path,
    *,
    cfg: llm_config.LlmConfig,
    env: Mapping[str, str],
    run: str,
    now: datetime,
    http: httpx.Client | None = None,
    n: int = ITEMS,
) -> RunResult:
    items = probe_items(suite, n)
    rows: list[EvalItemRow] = []
    used = 0
    for link in cfg.chain:
        one = cfg.model_copy(update={"chain": [link]})
        chain = Chain(FEATURE, root, cfg=one, env=env, http=http, requests=used)
        res = run_items(
            suite, scorer, chain, items, slice_name="probe", run=run, now=now, use_cache=False
        )
        used = chain.requests
        # a row with no call (no key) still names the model it was meant for
        rows.extend(r.model_copy(update={"model": link.model}) for r in res.rows)
        if res.stopped:
            return RunResult(rows, res.stopped)
    return RunResult(rows)
