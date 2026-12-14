"""Eval health (ADR-101): a pooled 7-day score per suite with two 95% intervals, per-item
regressions and the probe's silent models, all computed by code from the eval rows.

- Pooled score: over the window, the latest scored result (pass, fail or error; never
  skipped) of every item variant; score = passes / scored. Error counts as not passed.
- Wilson score interval: binomial, treats every variant as independent.
- Bootstrap by question: resamples items (with all their variants) with replacement, so
  paraphrases of one question are not counted as independent evidence. Seeded: the same rows
  always give the same interval.
- Regression: an item variant whose latest scored result is not a pass while the scored
  result before it was a pass ("passed before, fails now").
- Probe: a model with no passing item in its latest probe while it was asked (not skipped).
"""

import math
import random
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb

from keystone.evals.runner import eval_items_dir

WINDOW_DAYS = 7
Z95 = 1.959963984540054
BOOTSTRAP_REPS = 2000
BOOTSTRAP_SEED = 101
VERSION = "v1"
SOURCES = [
    {
        "name": "Keystone golden sets and eval runs",
        "url": "https://github.com/azzammasood/keystone-pipeline/tree/main/evals",
    }
]
LIMITATIONS = [
    "Scores measure the language-model features against hand-written golden sets; they are "
    "not a measure of the radar's signals.",
    "Skipped items (every call rate limited, or no provider key) are left out of the score.",
    "A suite is below its floor only when the whole 95% Wilson interval is under it.",
    "Answers are cached by (model, prompt): a score changes when a prompt, a golden item or the "
    "answering model changes, not from day to day.",
]


@dataclass(frozen=True)
class Result:
    suite: str
    item_id: str
    variant: int
    status: str
    run_at: datetime
    slice: str
    model: str | None


def load_results(root: Path) -> list[Result]:
    folder = eval_items_dir(root)
    if not any(folder.glob("*.parquet")):
        return []
    glob = (folder / "*.parquet").as_posix()
    rows = duckdb.sql(
        "SELECT suite, item_id, variant, status, run_at, slice, model "
        f"FROM read_parquet('{glob}', union_by_name = true) ORDER BY run_at, item_id, variant"
    ).fetchall()
    return [Result(s, i, int(v), st, at.astimezone(UTC), sl, m) for s, i, v, st, at, sl, m in rows]


def wilson(k: int, n: int, z: float = Z95) -> tuple[float, float]:
    if n == 0:
        raise ValueError("no trials")
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def bootstrap(
    by_item: dict[str, tuple[int, int]],
    reps: int = BOOTSTRAP_REPS,
    seed: int = BOOTSTRAP_SEED,
) -> tuple[float, float]:
    """95% percentile interval of the pooled score, resampling items (passes, scored)."""
    groups = [by_item[k] for k in sorted(by_item)]
    if not groups:
        raise ValueError("no items")
    rng = random.Random(seed)
    scores = []
    for _ in range(reps):
        k = n = 0
        for _ in groups:
            gk, gn = groups[rng.randrange(len(groups))]
            k, n = k + gk, n + gn
        scores.append(k / n)
    scores.sort()
    lo = scores[int(0.025 * (reps - 1))]
    hi = scores[int(math.ceil(0.975 * (reps - 1)))]
    return lo, hi


def _latest_scored(results: Sequence[Result]) -> dict[tuple[str, str, int], list[Result]]:
    """Scored results (no skips, no probe) per (suite, item, variant), oldest first."""
    hist: dict[tuple[str, str, int], list[Result]] = defaultdict(list)
    for r in results:
        if r.slice != "probe" and r.status != "skipped":
            hist[(r.suite, r.item_id, r.variant)].append(r)
    return hist


def health_rows(
    results: Sequence[Result],
    floors: dict[str, float],
    as_of: datetime,
) -> list[dict[str, Any]]:
    start = as_of - timedelta(days=WINDOW_DAYS)
    inside = [r for r in results if start < r.run_at <= as_of]
    hist = _latest_scored(inside)
    skipped: dict[str, set[tuple[str, int]]] = defaultdict(set)
    for r in inside:
        if r.slice != "probe" and r.status == "skipped":
            skipped[r.suite].add((r.item_id, r.variant))
    out = []
    for suite in sorted(set(floors) | {k[0] for k in hist}):
        by_item: dict[str, tuple[int, int]] = {}
        for (s, item, _variant), rs in hist.items():
            if s != suite:
                continue
            k, n = by_item.get(item, (0, 0))
            by_item[item] = (k + (rs[-1].status == "pass"), n + 1)
        scored_keys = {(i, v) for (s, i, v) in hist if s == suite}
        k = sum(p for p, _ in by_item.values())
        n = sum(c for _, c in by_item.values())
        floor = floors.get(suite)
        row: dict[str, Any] = {
            "suite": suite,
            "window_start": start.isoformat(),
            "window_end": as_of.isoformat(),
            "items": len(by_item),
            "scored": n,
            "passed": k,
            "skipped": len(skipped[suite] - scored_keys),
            "score": None,
            "wilson_low": None,
            "wilson_high": None,
            "bootstrap_low": None,
            "bootstrap_high": None,
            "floor": floor,
            "status": "no_data",
        }
        if n:
            wl, wh = wilson(k, n)
            bl, bh = bootstrap(by_item)
            score = k / n
            row.update(
                score=round(score, 4),
                wilson_low=round(wl, 4),
                wilson_high=round(wh, 4),
                bootstrap_low=round(bl, 4),
                bootstrap_high=round(bh, 4),
                # below the floor only when the whole Wilson interval is: no flapping on small n
                status="below_floor" if floor is not None and wh < floor else "ok",
            )
        out.append(row)
    return out


def regressions(
    results: Sequence[Result], current: set[tuple[str, str, int]] | None = None
) -> list[Result]:
    """Latest scored result is not a pass, the one before it was. `current`: the (suite, item,
    variant) keys of today's golden sets, so a deleted or renamed item stops being reported."""
    found = []
    for key, rs in _latest_scored(results).items():
        if current is not None and key not in current:
            continue
        if len(rs) >= 2 and rs[-1].status != "pass" and rs[-2].status == "pass":
            found.append(rs[-1])
    return sorted(found, key=lambda r: (r.suite, r.item_id, r.variant))


def silent_models(results: Sequence[Result]) -> list[tuple[str, int, int]]:
    """(model, asked, errors) for models whose latest probe passed nothing although asked."""
    probes = [r for r in results if r.slice == "probe" and r.model]
    if not probes:
        return []
    latest: dict[str, datetime] = {}
    for r in probes:
        assert r.model is not None
        latest[r.model] = max(latest.get(r.model, r.run_at), r.run_at)
    out = []
    for model, at in sorted(latest.items()):
        rs = [r for r in probes if r.model == model and r.run_at == at]
        asked = [r for r in rs if r.status != "skipped"]
        if asked and not any(r.status == "pass" for r in asked):
            out.append((model, len(asked), sum(r.status == "error" for r in asked)))
    return out


def notices(
    health: Sequence[dict[str, Any]],
    regressed: Sequence[Result],
    silent: Sequence[tuple[str, int, int]],
) -> str:
    """Markdown for the "[keystone] AI eval notices" issue; empty when there is nothing."""
    parts: list[str] = []
    low = [h for h in health if h["status"] == "below_floor"]
    if low:
        parts.append("**Below floor (pooled 7-day score):**")
        for h in low:
            parts.append(
                f"- `{h['suite']}`: {h['score']:.3f} (Wilson 95% {h['wilson_low']:.3f} to "
                f"{h['wilson_high']:.3f}, by-question bootstrap {h['bootstrap_low']:.3f} to "
                f"{h['bootstrap_high']:.3f}; {h['passed']}/{h['scored']} variants) under the "
                f"floor {h['floor']:.2f}"
            )
    if regressed:
        parts.append("**Regressions (passed before, fails now):**")
        for r in regressed:
            parts.append(
                f"- `{r.suite}` item `{r.item_id}` variant {r.variant}: {r.status} on "
                f"{r.run_at:%Y-%m-%d %H:%M}Z ({r.slice}, model {r.model or 'none'})"
            )
    if silent:
        parts.append("**Chain models that answered nothing in the latest weekly probe:**")
        for model, asked, errors in silent:
            parts.append(f"- `{model}`: {asked} items asked, {errors} errors, 0 passed")
    return "\n".join(parts)
