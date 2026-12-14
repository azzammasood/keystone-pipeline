"""Backtest v2: every repository-level incident of the Incident Atlas (F2, ADR-096).

v1 (`backtest.py`, `config/incidents.yml`) scores three famous incidents chosen after the fact
and stays unchanged beside this. v2 takes its incidents from `marts.fct_incident_label`: OSV
advisories that the labeller classified as account takeover, maintainer handover, protestware
or malicious release (two models agreeing, evidence found by code). The package, its mapped
repositories and the date come from OSV and the mapping, never from the model.

- Incidents, not records: one incident often has several OSV records (a GHSA and a later
  `MAL-*` import, or one record per affected version range). Labelled advisories of the same
  class that share a mapped repository are one incident, and its cut comes from the earliest
  of them, so a record published long after the event does not move the cut past it.
  Withdrawn advisories are left out.
- Cut: the first instant of that earliest publication month (UTC), as in v1, so nothing from
  the disclosure month is read. With no rollup data every incident is pending; incidents whose
  cut is before the rollup's first month are counted as before the data and not scored.
- Each cut is scored once with v1's rules: the coverage gate, the 90th-percentile flag and the
  runtime leakage check (every row at or after the cut removed must give identical signals).
  Each incident is ranked within the active repositories plus its own repositories, as in v1.
- Chance: an incident with k scored repositories is flagged by chance with probability
  1 - 0.9^k (any of them in the top 10%), so the tail is an exact Poisson-binomial one.
- Per class: the share flagged, a 95% Wilson interval, the expected flags by chance and the
  probability of at least as many flags by chance.

Wording: signals, not predictions; a miss is reported as a miss.
"""

import json
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from keystone.score import backtest as v1
from keystone.score import model, signals
from keystone.score.signals import Inputs, Window

VERSION = "backtest.v2"
REPO_LEVEL = ("account_takeover", "maintainer_handover", "protestware", "malicious_release")
Z95 = 1.959964


@dataclass(frozen=True)
class LabelledIncident:
    vuln_ids: tuple[str, ...]  # earliest first
    incident_class: str
    published_at: datetime  # earliest publication among its records
    repo_ids: tuple[int, ...]

    @property
    def vuln_id(self) -> str:
        return self.vuln_ids[0]

    @property
    def cut(self) -> datetime:
        return signals.month_start(self.published_at)


def has_labels(inp: Inputs) -> bool:
    if not inp.vuln_data:
        return False
    return "marts.fct_incident_label" in signals._tables(inp.con, "w")


def advisories(inp: Inputs) -> list[tuple[str, str, datetime, tuple[int, ...]]]:
    """(vuln_id, class, published, mapped repositories) of every repository-level labelled
    advisory that is not withdrawn and maps to at least one repository."""
    if not has_labels(inp):
        return []
    rows = inp.con.execute(
        "SELECT l.vuln_id, MAX(l.incident_class), MIN(v.published_at), "
        "list(DISTINCT m.repo_id ORDER BY m.repo_id) "
        "FROM w.marts.fct_incident_label AS l "
        "JOIN w.marts.fct_vuln AS v USING (vuln_id) "
        "JOIN mapped AS m USING (package_key) "
        "WHERE l.is_repo_level AND v.published_at IS NOT NULL "
        "GROUP BY l.vuln_id HAVING BOOL_AND(v.withdrawn_at IS NULL) ORDER BY l.vuln_id"
    ).fetchall()
    return [(str(r[0]), str(r[1]), r[2].astimezone(UTC), tuple(int(x) for x in r[3])) for r in rows]


def group(rows: list[tuple[str, str, datetime, tuple[int, ...]]]) -> list[LabelledIncident]:
    """Advisories of one class sharing a repository (transitively) are one incident."""
    parent = list(range(len(rows)))

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    seen: dict[tuple[str, int], int] = {}
    for i, (_, cls, _, repos) in enumerate(rows):
        for rid in repos:
            j = seen.setdefault((cls, rid), i)
            parent[root(i)] = root(j)
    members: dict[int, list[int]] = defaultdict(list)
    for i in range(len(rows)):
        members[root(i)].append(i)
    out = []
    for idx in members.values():
        part = sorted((rows[i] for i in idx), key=lambda r: (r[2], r[0]))
        out.append(
            LabelledIncident(
                tuple(r[0] for r in part),
                part[0][1],
                part[0][2],
                tuple(sorted({x for r in part for x in r[3]})),
            )
        )
    return sorted(out, key=lambda i: (i.published_at, i.vuln_id))


def load(inp: Inputs) -> list[LabelledIncident]:
    """Repository-level labelled incidents (see the module docstring)."""
    return group(advisories(inp))


def data_start(inp: Inputs) -> datetime | None:
    (first,) = inp.con.execute("SELECT min(window_start) FROM repo_hour").fetchone() or (None,)
    return signals.month_start(first.astimezone(UTC)) if first is not None else None


def wilson(hits: int, n: int, z: float = Z95) -> tuple[float, float] | None:
    if n == 0:
        return None
    p = hits / n
    den = 1 + z * z / n
    mid = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return round(max(0.0, mid - half), 4), round(min(1.0, mid + half), 4)


def chance_of_flag(k: int) -> float:
    """Probability that at least one of k repositories is in the top share by chance."""
    return 1 - (v1.FLAG_PERCENTILE / 100) ** k


def tail(hits: int, probs: list[float]) -> float:
    """P(at least `hits` successes) of independent trials with `probs` (Poisson-binomial)."""
    dist = [1.0]
    for p in probs:
        nxt = [0.0] * (len(dist) + 1)
        for k, q in enumerate(dist):
            nxt[k] += q * (1 - p)
            nxt[k + 1] += q * p
        dist = nxt
    return min(1.0, sum(dist[hits:]))


def score_cut(
    inp: Inputs, cut: datetime, incs: list[LabelledIncident], rules: model.Rules
) -> list[dict[str, Any]]:
    w = Window(cut)
    cov = min(signals.hour_coverage(inp, w), signals.hour_coverage(inp, w, recent=True))
    base = {"cut": cut.isoformat(), "hour_coverage": cov}
    if cov == 0 or cov < v1.MIN_HOUR_COVERAGE:
        status = "pending data" if cov == 0 else "partial data"
        return [{**_head(i), **base, "outcome": status, "repos": []} for i in incs]
    found = sorted({r for i in incs for r in i.repo_ids})
    sig = signals.compute(inp, w, min_human_events=v1.ACTIVE_EVENTS, keep=found)
    # Active repositories only, then each incident adds its own (v1's reference per incident).
    active = {r: s for r, s in sig.items() if s.get("human_events", 0) >= v1.ACTIVE_EVENTS}
    active_ref = v1._reference(active, rules)
    leak = "pass" if v1.leakage_check(inp, w, found) else "FAIL"
    out = []
    for i in incs:
        own: dict[int, dict[str, Any]] = {r: sig[r] for r in i.repo_ids if r in sig}
        ref: dict[int, float] = {
            **active_ref,
            **v1._reference(own, rules, i.repo_ids),
        }
        pop = list(ref.values())
        repos = []
        for rid in i.repo_ids:
            if rid not in sig:
                repos.append({"repo_id": rid, "status": "no activity in window"})
                continue
            sc = model.score(rid, cut.isoformat(), sig[rid], None, rules)
            p = None if sc.fragility is None else v1.percentile(sc.fragility, pop)
            repos.append(
                {
                    "repo_id": rid,
                    "status": "scored" if sc.fragility is not None else sc.note,
                    "fragility": sc.fragility,
                    "percentile": p,
                    "flagged": p is not None and p >= v1.FLAG_PERCENTILE,
                }
            )
        if not any(r.get("fragility") is not None for r in repos):
            outcome = "not scored (see repositories)"
        else:
            outcome = "flagged" if any(r.get("flagged") for r in repos) else "miss"
        out.append(
            {
                **_head(i),
                **base,
                "outcome": outcome,
                "reference_size": len(pop),
                "chance_of_flag": round(
                    chance_of_flag(sum(r.get("percentile") is not None for r in repos)), 4
                ),
                "leakage_check": leak,
                "repos": repos,
            }
        )
    return out


def _head(i: LabelledIncident) -> dict[str, Any]:
    return {
        "vuln_id": i.vuln_id,
        "vuln_ids": list(i.vuln_ids),
        "cut_basis": "earliest publication among the incident's labelled records",
        "incident_class": i.incident_class,
        "published_at": i.published_at.isoformat(),
        "source": f"https://osv.dev/vulnerability/{i.vuln_id}",
    }


def evaluation(results: list[dict[str, Any]]) -> dict[str, Any]:
    chance = 1 - v1.FLAG_PERCENTILE / 100
    out: dict[str, Any] = {"chance_flag_rate_per_repo": round(chance, 4), "per_class": {}}
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in results:
        groups[r["incident_class"]].append(r)
        groups["all"].append(r)
    for cls in (*REPO_LEVEL, "all"):
        rs = groups.get(cls, [])
        scored = [r for r in rs if r["outcome"] in ("flagged", "miss")]
        n, hits = len(scored), sum(r["outcome"] == "flagged" for r in scored)
        probs = [r["chance_of_flag"] for r in scored]
        out["per_class"][cls] = {
            "incidents": len(rs),
            "scored": n,
            "flagged": hits,
            "hit_rate": round(hits / n, 4) if n else None,
            "interval_95": wilson(hits, n),
            "expected_flags_by_chance": round(sum(probs), 4) if n else None,
            "p_at_least_as_many_flags_by_chance": round(tail(hits, probs), 4) if n else None,
            "not_scored": dict(
                sorted(
                    {
                        o: sum(r["outcome"] == o for r in rs)
                        for o in {r["outcome"] for r in rs} - {"flagged", "miss"}
                    }.items()
                )
            ),
        }
    return out


def run(
    inp: Inputs, incidents: list[LabelledIncident], rules: model.Rules = model.RULES
) -> dict[str, Any]:
    start = data_start(inp)
    results: list[dict[str, Any]] = []
    if start is None:  # no rollup rows at all: every incident waits for data
        before: list[LabelledIncident] = []
        results = [
            {**_head(i), "cut": i.cut.isoformat(), "hour_coverage": 0.0,
             "outcome": "pending data", "repos": []}
            for i in incidents
        ]  # fmt: skip
    else:
        before = [i for i in incidents if i.cut < start]
        by_cut: dict[datetime, list[LabelledIncident]] = defaultdict(list)
        for i in incidents:
            if i.cut >= start:
                by_cut[i.cut].append(i)
        for cut in sorted(by_cut):
            results.extend(score_cut(inp, cut, by_cut[cut], rules))
    return {
        "backtest_version": VERSION,
        "score_version": model.SCORE_VERSION,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "labels_available": has_labels(inp),
        "data_start": start.isoformat() if start else None,
        "labelled_incidents": len(incidents),
        "before_data_start": len(before),
        "rules": {
            "min_hour_coverage": v1.MIN_HOUR_COVERAGE,
            "active_events": v1.ACTIVE_EVENTS,
            "flag_percentile": v1.FLAG_PERCENTILE,
        },
        "inputs": {"actor_data": inp.actor_data, "vuln_data": inp.vuln_data},
        "incidents": results,
        "evaluation": evaluation(results),
    }


def _iv(iv: list[float] | tuple[float, float] | None) -> str:
    return "n/a" if iv is None else f"{iv[0]:.2f} to {iv[1]:.2f}"


def report_md(res: dict[str, Any]) -> str:
    lines = [
        "# Backtest v2 report (Incident Atlas)",
        "",
        f"Generated by `keystone score backtest --version v2` ({res['backtest_version']}, "
        f"{res['score_version']}, {res['generated_at'][:10]}). ADR-096. v1 (`backtest.md`) is "
        "unchanged.",
        "",
        "Incidents are OSV advisories that the incident labeller classified as account takeover,",
        "maintainer handover, protestware or malicious release, with two models agreeing; the",
        "labels are a model's reading of the advisory, checked by code, and the gold-set quality",
        "is in `incident-atlas.md`. Packages, repositories and dates come from OSV and the",
        "mapping. Fragility is a signal, not a prediction; a miss is reported as a miss. The",
        "mapping is today's snapshot, so packages whose repository is gone are not counted.",
        "",
        f"Labelled repository-level incidents: {res['labelled_incidents']}; before the data's "
        f"start ({(res['data_start'] or 'no data')[:10]}): {res['before_data_start']}. "
        f"Inputs: per-actor data {'yes' if res['inputs']['actor_data'] else 'no'}, OSV "
        f"{'yes' if res['inputs']['vuln_data'] else 'no'}, labels "
        f"{'yes' if res['labels_available'] else 'no'}.",
        "",
        f"A repository is flagged at a cut when its fragility is at or above the "
        f"{res['rules']['flag_percentile']:.0f}th percentile of active repositories; by chance "
        f"each repository is flagged with probability "
        f"{res['evaluation']['chance_flag_rate_per_repo']:.0%}, an incident with k repositories "
        "with 1 - 0.9^k. Records of one class that share a repository are one incident, cut at "
        "the earliest of them.",
        "",
        "| Class | Incidents | Scored | Flagged | Hit rate | 95% interval | Expected by chance "
        "| P(chance >= flags) |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for cls, s in res["evaluation"]["per_class"].items():
        hr = "n/a" if s["hit_rate"] is None else f"{s['hit_rate']:.2f}"
        pt, ex = s["p_at_least_as_many_flags_by_chance"], s["expected_flags_by_chance"]
        lines.append(
            f"| {cls} | {s['incidents']} | {s['scored']} | {s['flagged']} | {hr} | "
            f"{_iv(s['interval_95'])} | {'n/a' if ex is None else f'{ex:.2f}'} | "
            f"{'n/a' if pt is None else f'{pt:.2f}'} |"
        )
    if res["incidents"]:
        lines += ["", "| Advisory | Class | Cut | Outcome | Hours covered | Leakage check |"]
        lines += ["| --- | --- | --- | --- | --- | --- |"]
        for i in res["incidents"]:
            lines.append(
                f"| [{i['vuln_id']}]({i['source']}) | {i['incident_class']} | {i['cut'][:10]} | "
                f"{i['outcome']} | {i['hour_coverage']:.1%} | "
                f"{i.get('leakage_check') or 'not run (no data)'} |"
            )
    else:
        lines += ["", "No labelled incident falls in the data's period yet: nothing is scored."]
    lines.append("")
    return "\n".join(lines)


def write(res: dict[str, Any], json_path: Path, md_path: Path | None) -> None:
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(res, indent=2, default=str) + "\n", "utf-8", newline="\n")
    if md_path is not None:
        md_path.write_text(report_md(res), "utf-8", newline="\n")
