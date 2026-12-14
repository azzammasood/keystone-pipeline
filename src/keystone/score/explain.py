"""The signal explainer (F4, ADR-098): why a repository has its fragility at a cut, and what
would change that signal. Code only, no model: every number here is exact.

score_v1's fragility is the weighted mean of the available components (model.py), so:
- **Shares** are exact, not estimates: component i adds `100 x w_i x s_i / W` points, where W
  is the available weight, and its share is those points over the fragility. Shares sum to 1
  whenever the fragility is above 0.
- **Movement**: the change in fragility and in each component's sub-score since the previous
  cut, when both cuts were scored.
- **Counterfactual** per available component: the highest sub-score (on score_v1's 4-decimal
  grid) at which the repository would be outside the top decile at this cut, with every other
  component held fixed, solved from the weights and checked by recomputing the fragility. When
  even a sub-score of 0 keeps it in the top decile, the component cannot do it alone.

Point-in-time: an explanation reads only the cut's own score and the fragilities of the
population scored at the same cut (plus the previous cut's score for the movement). The top
decile is the backtest's flag rule (backtest.FLAG_PERCENTILE): a fragility whose percentile in
the population, the repository included, is at least 90.

Wording: these explain signals; nothing here is a prediction.
"""

import math
from typing import Any

from keystone.score import model

EXPLAIN_VERSION = "explain_v1"
FLAG_PERCENTILE = 90.0  # equal to backtest.FLAG_PERCENTILE (a test keeps them equal)
GRID = 10_000  # sub-scores are published with 4 decimals (model._ok)


def percentile(value: float, population: list[float]) -> float:
    """Share of the population at or below `value`, in percent (backtest.percentile)."""
    if not population:
        return 0.0
    return round(100 * sum(1 for p in population if p <= value) / len(population), 2)


def in_top_decile(value: float, others: list[float]) -> bool:
    """The flag rule, with the repository ranked among the others at `value`."""
    return percentile(value, [*others, value]) >= FLAG_PERCENTILE


def others_of(own: float, population: list[float]) -> list[float]:
    """The population without one entry of the repository's own fragility."""
    rest = list(population)
    if own in rest:
        rest.remove(own)
    return rest


def outside_at_most(others: list[float]) -> float | None:
    """The highest fragility (2 decimals, as published) outside the top decile, given the
    other repositories at the cut; None when no fragility in [0, 100] is outside it.

    `in_top_decile` only changes at the others' values, so the answer is just below the
    lowest of them that is flagged, or the highest of them when none is."""
    if in_top_decile(0.0, others):
        return None
    for v in sorted(set(others)):
        if in_top_decile(v, others):
            x = round(v - 0.01, 2)
            # fragilities are published with 2 decimals, so nothing lies between x and v
            while x >= 0 and in_top_decile(x, others):
                x = round(x - 0.01, 2)
            return x if x >= 0 else None
    return max(others)  # none of the others is flagged: only a value above them all is


def _avail(components: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [c for c in components if c.get("available") and c.get("sub") is not None]


def shares(components: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each component's weight renormalised over the available weight, its points of
    fragility and its exact share of it (None for unavailable components, or when the
    fragility is 0)."""
    avail = _avail(components)
    w = sum(float(c["weight"]) for c in avail)
    pts = {c["name"]: 100 * float(c["weight"]) * float(c["sub"]) / w for c in avail} if w else {}
    total = sum(pts.values())
    out = []
    for c in components:
        name = c["name"]
        on = name in pts
        out.append(
            {
                "name": name,
                "available": on,
                "sub": c.get("sub") if on else None,
                "weight": c["weight"],
                "effective_weight": float(c["weight"]) / w if on else None,
                "points": pts[name] if on else None,
                "share": pts[name] / total if on and total > 0 else None,
            }
        )
    return out


def counterfactual(
    components: list[dict[str, Any]], name: str, target: float | None
) -> dict[str, Any]:
    """The highest sub-score of `name` at which the fragility, recomputed with the others
    fixed, is at most `target`; or why there is none."""
    avail = _avail(components)
    mine = next((c for c in avail if c["name"] == name), None)
    if mine is None:
        return {"reachable": False, "needed_sub": None, "change": None, "why": "not available"}
    if target is None:
        return {
            "reachable": False,
            "needed_sub": None,
            "change": None,
            "why": "too few scored repositories at this cut for any fragility to leave the "
            "top decile",
        }
    pairs = [(float(c["weight"]), float(c["sub"])) for c in avail if c["name"] != name]
    wj = float(mine["weight"])
    w = wj + sum(p[0] for p in pairs)

    def frag(s: float) -> float:
        return model.weighted_fragility([*pairs, (wj, s)])

    if frag(0.0) > target:
        return {
            "reachable": False,
            "needed_sub": None,
            "change": None,
            "why": "this signal alone cannot move the repository out of the top decile",
        }
    exact = (target * w / 100 - sum(a * b for a, b in pairs)) / wj
    # Rounding the fragility to 2 decimals lets sub-scores a little above `exact` pass too:
    # start above that margin and step down to the highest one that passes.
    margin = math.ceil(0.01 * w / wj / 100 * GRID) + 1
    k = min(GRID, max(0, math.floor(exact * GRID) + margin))
    while k > 0 and frag(k / GRID) > target:
        k -= 1
    needed = k / GRID
    return {
        "reachable": True,
        "needed_sub": needed,
        "change": round(needed - float(mine["sub"]), 4),
        "why": "solved from the weights with the other signals held fixed",
    }


def movement(current: dict[str, Any], previous: dict[str, Any] | None) -> dict[str, Any] | None:
    """Fragility and sub-score changes since the previous cut (both scored), else None."""
    if previous is None or previous.get("fragility") is None or current.get("fragility") is None:
        return None
    if str(previous["cut"]) >= str(current["cut"]):
        return None
    pv, cv = previous.get("score_version"), current.get("score_version")
    if pv and cv and pv != cv:  # never mix score versions (a version is set at a break)
        return None
    now = {c["name"]: c["sub"] for c in _avail(current["components"])}
    comps = []
    for c in _avail(previous["components"]):
        sub = now.get(c["name"])
        comps.append(
            {
                "name": c["name"],
                "previous_sub": c["sub"],
                "sub_change": None if sub is None else round(float(sub) - float(c["sub"]), 4),
            }
        )
    return {
        "previous_cut": previous["cut"],
        "previous_fragility": previous["fragility"],
        "fragility_change": round(float(current["fragility"]) - float(previous["fragility"]), 2),
        "components": comps,
    }


def previous_from_movement(
    m: dict[str, Any] | None, score_version: str | None = None
) -> dict[str, Any] | None:
    """A previous cut's score rebuilt from a published movement, so a later run at the same cut
    keeps comparing with the same previous cut."""
    if not m:
        return None
    return {
        "score_version": score_version,  # a movement only exists between equal versions
        "cut": m["previous_cut"],
        "fragility": m["previous_fragility"],
        "components": [
            {"name": c["name"], "available": True, "sub": c["previous_sub"]}
            for c in m["components"]
        ],
    }


def explain(
    score: dict[str, Any],
    population: list[float],
    previous: dict[str, Any] | None = None,
    reference: str = "scored repositories at this cut",
) -> dict[str, Any] | None:
    """The explanation of one score (model.Score.as_dict() or a page row): None when the score
    has no fragility. `population` holds the fragilities scored at the same cut, this
    repository's included."""
    f = score.get("fragility")
    if f is None:
        return None
    f = float(f)
    others = others_of(f, population)
    target = outside_at_most(others)
    flagged = in_top_decile(f, others)
    drivers = shares(score["components"])
    for d in drivers:
        if not d["available"]:
            d["counterfactual"] = None
        elif not flagged:
            d["counterfactual"] = {
                "reachable": True,
                "needed_sub": None,
                "change": None,
                "why": "already outside the top decile",
            }
        else:
            d["counterfactual"] = counterfactual(score["components"], d["name"], target)
    drivers.sort(key=lambda d: (not d["available"], -(d["points"] or 0.0), d["name"]))
    return {
        "explain_version": EXPLAIN_VERSION,
        "cut": score["cut"],
        "fragility": f,
        "reference": reference,
        "reference_size": len(others) + 1,
        "percentile": percentile(f, [*others, f]),
        "in_top_decile": flagged,
        "outside_top_decile_at_most": target,
        "drivers": drivers,
        "movement": movement(score, previous),
    }
