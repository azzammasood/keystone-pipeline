"""Labeller quality against the gold set (F2, ADR-096).

`evals/incident_label/gold.yml` holds hand-labelled advisories with sources. Measured here,
from the labeller's own rows (never re-typed):
- per class: precision (of the labels given, the share gold agrees with) and recall (of the gold
  items of a class, the share labelled with it); an abstention counts against recall only;
- abstain rate: gold items the labeller left unlabelled (unclear, a failed check, or the two
  models disagreeing);
- Cohen's kappa between the two models' answered classes, and between the final labels and
  gold on the items labelled.
Every figure is published as measured, including when it is poor; a value that cannot be
computed (no items) is null, never guessed.
"""

import json
from collections import Counter
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path
from typing import Any

import yaml

from keystone.atlas import label as lb
from keystone.paths import REPO_ROOT

GOLD = REPO_ROOT / "evals" / "incident_label" / "gold.yml"


@dataclass(frozen=True)
class GoldItem:
    vuln_id: str
    ecosystem: str
    incident_class: str
    sources: list[str]


def load_gold(path: Path = GOLD) -> tuple[dict[str, Any], list[GoldItem]]:
    raw = yaml.safe_load(path.read_text("utf-8"))
    items = []
    seen: set[str] = set()
    for i in raw["items"]:
        if i["incident_class"] not in lb.CLASSES:
            raise ValueError(f"{i['vuln_id']}: unknown class {i['incident_class']!r}")
        if not i.get("sources"):
            raise ValueError(f"{i['vuln_id']}: no source")
        if i["vuln_id"] in seen:
            raise ValueError(f"{i['vuln_id']}: listed twice")
        seen.add(i["vuln_id"])
        items.append(GoldItem(i["vuln_id"], i["ecosystem"], i["incident_class"], i["sources"]))
    meta = {k: v for k, v in raw.items() if k != "items"}
    return meta, items


def kappa(pairs: list[tuple[str, str]]) -> float | None:
    """Cohen's kappa of two raters; None with no pairs or when chance agreement is total."""
    n = len(pairs)
    if not n:
        return None
    observed = sum(a == b for a, b in pairs) / n
    left, right = Counter(a for a, _ in pairs), Counter(b for _, b in pairs)
    expected = sum(left[c] * right[c] for c in set(left) | set(right)) / n**2
    if expected >= 1:
        return None
    return round((observed - expected) / (1 - expected), 4)


def latest(rows: list[dict[str, Any]], prompt_version: str = lb.PROMPT_VERSION) -> dict[str, Any]:
    """The latest decision per advisory under one prompt version."""
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        if r["prompt_version"] != prompt_version:
            continue
        prev = out.get(r["vuln_id"])
        if prev is None or r["labelled_at"] > prev["labelled_at"]:
            out[r["vuln_id"]] = r
    return out


def evaluate(gold: list[GoldItem], rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_id = latest(rows)
    judged = [(g, by_id[g.vuln_id]) for g in gold if g.vuln_id in by_id]
    n = len(judged)
    per_class: dict[str, dict[str, Any]] = {}
    for c in lb.LABELS:
        tp = sum(1 for g, r in judged if r["incident_class"] == c and g.incident_class == c)
        given = sum(1 for _, r in judged if r["incident_class"] == c)
        actual = sum(1 for g, _ in judged if g.incident_class == c)
        per_class[c] = {
            "gold": actual,
            "labelled": given,
            "correct": tp,
            "precision": round(tp / given, 4) if given else None,
            "recall": round(tp / actual, 4) if actual else None,
        }
    abstained = [r for _, r in judged if r["incident_class"] is None]
    models = [
        (r["first_class"], r["second_class"])
        for _, r in judged
        if r["first_class"] is not None and r["second_class"] is not None
    ]
    vs_gold = [(r["incident_class"], g.incident_class) for g, r in judged if r["incident_class"]]
    reasons = Counter(r["reason"] for _, r in judged if r["incident_class"] is None)
    last = max((r["labelled_at"] for _, r in judged), default=None)
    return {
        "prompt_version": lb.PROMPT_VERSION,
        "gold_items": len(gold),
        "judged": n,
        "not_judged": sorted(g.vuln_id for g in gold if g.vuln_id not in by_id),
        "labelled": n - len(abstained),
        "abstain_rate": round(len(abstained) / n, 4) if n else None,
        "abstain_reasons": dict(sorted(reasons.items())),
        "accuracy_when_labelled": (
            round(sum(a == b for a, b in vs_gold) / len(vs_gold), 4) if vs_gold else None
        ),
        "kappa_between_models": kappa(models),
        "kappa_models_pairs": len(models),
        "kappa_vs_gold": kappa(vs_gold),
        "per_class": per_class,
        "models": sorted({m for _, r in judged for m in (r["model"], r["second_model"])}),
        "last_labelled_at": last.astimezone(UTC).isoformat() if last else None,
    }


def _f(v: float | None) -> str:
    return "n/a" if v is None else f"{v:.2f}"


def report_md(ev: dict[str, Any], meta: dict[str, Any]) -> str:
    lines = [
        "# Incident Atlas: labeller evaluation",
        "",
        "Generated by `keystone atlas eval` (ADR-096). The labeller classifies OSV advisories;",
        "code keeps a label only when the evidence span occurs in the advisory and two different",
        "models agree. Figures below are measured against the gold set and published as they",
        "are, including when they are poor.",
        "",
        f"Gold set: {ev['gold_items']} advisories, {meta.get('status', 'status not given')}.",
        "",
    ]
    if not ev["judged"]:
        return "\n".join(
            [*lines, "No gold advisory has been labelled yet, so nothing is measured.", ""]
        )
    lines += [
        f"Prompt `{ev['prompt_version']}`; models {', '.join(ev['models'])}; last label "
        f"{(ev['last_labelled_at'] or '')[:10]}.",
        "",
        f"- Judged: {ev['judged']} of {ev['gold_items']} (not judged: "
        f"{len(ev['not_judged'])}); labelled {ev['labelled']}.",
        f"- Abstain rate: {_f(ev['abstain_rate'])} "
        f"({', '.join(f'{k} {v}' for k, v in ev['abstain_reasons'].items()) or 'none'}).",
        f"- Accuracy when labelled: {_f(ev['accuracy_when_labelled'])}; Cohen's kappa vs gold: "
        f"{_f(ev['kappa_vs_gold'])}.",
        f"- Cohen's kappa between the two models: {_f(ev['kappa_between_models'])} "
        f"({ev['kappa_models_pairs']} pairs).",
        "",
        "| Class | Gold | Labelled | Correct | Precision | Recall |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for c, s in ev["per_class"].items():
        lines.append(
            f"| {c} | {s['gold']} | {s['labelled']} | {s['correct']} | "
            f"{_f(s['precision'])} | {_f(s['recall'])} |"
        )
    lines.append("")
    return "\n".join(lines)


def write(ev: dict[str, Any], meta: dict[str, Any], json_path: Path, md_path: Path | None) -> None:
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(ev, indent=2) + "\n", "utf-8", newline="\n")
    if md_path is not None:
        md_path.write_text(report_md(ev, meta), "utf-8", newline="\n")
