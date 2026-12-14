"""Chaos eval for drift triage: synthetic drift on the fixture hours (F6, ADR-100).

Each case in `evals/drift/cases.yml` parses one fixture hour clean (the earlier hour), then
writes each step's mutations, cumulatively, as later hours, and runs `triage()` over them with
every other fixture hour as the no-regression set. Models are mocked; the deterministic code
(findings, gate, era-break check) is the real one. Mocks:
- `oracle`: labels every finding from the case's truth (an upper bound for code's part);
- `swap`: like oracle, but pairs each rename with the wrong path (the next rename's, or a
  decoy when there is one rename): tests whether the gate lets a wrong alias through;
- `all_additive`: calls everything additive (a lazy or broken model);
- `none`: no model at all (code's rules only).
No live model is called, so these numbers say nothing about a real model's labels.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import yaml

from keystone.parsers.drift import Registry
from keystone.parsers.mutate import Mutation, mutate_file
from keystone.parsers.privacy import ActorHasher
from keystone.parsers.triage import Classifier, HourInput, Report, parser, triage
from keystone.paths import REPO_ROOT

EVAL_DIR = REPO_ROOT / "evals" / "drift"
CASES_PATH = EVAL_DIR / "cases.yml"
MOCKS = ("oracle", "swap", "all_additive", "none")
DECOY = "payload.decoy"


@dataclass(frozen=True)
class Case:
    name: str
    hour: str
    steps: list[list[Mutation]]
    renames: dict[str, str]
    removals: list[str]
    era_break: bool | None
    additive: list[str]


def load_cases(path: Path = CASES_PATH) -> list[Case]:
    raw = yaml.safe_load(path.read_text("utf-8"))["cases"]
    out = []
    for c in raw:
        exp = c.get("expect") or {}
        out.append(
            Case(
                name=c["name"],
                hour=str(c["hour"]),
                steps=[[Mutation(**m) for m in step] for step in c["steps"]],
                renames=dict(exp.get("renames") or {}),
                removals=list(exp.get("removals") or []),
                era_break=exp.get("era_break"),
                additive=list(exp.get("additive") or []),
            )
        )
    return out


def mock(name: str, case: Case) -> Classifier | None:
    if name == "none":
        return None
    reads = list(case.renames)
    sources = {v: k for k, v in case.renames.items()}

    def wrong(items: list[str], i: int) -> str:
        return items[(i + 1) % len(items)] if len(items) > 1 else DECOY

    def label(f: dict[str, Any]) -> tuple[str, str]:
        path, kind = f["path"], f["kind"]
        if name == "all_additive":
            return "additive_unread", ""
        if kind == "missing_read":
            if path in case.renames:
                if name == "swap":
                    return "rename", wrong([case.renames[r] for r in reads], reads.index(path))
                return "rename", case.renames[path]
            return "removal", ""
        if path in sources:
            if name == "swap":
                order = list(sources)
                return "rename", wrong([sources[s] for s in order], order.index(path))
            return "rename", sources[path]
        if any(s.startswith(path + ".") or path.startswith(s + ".") for s in sources):
            return "other", ""  # parents and children of a moved field
        return "additive_unread", ""

    def classify(facts: dict[str, Any]) -> dict[str, Any]:
        items = []
        for f in facts["findings"]:
            cls, pair = label(f)
            items.append({"id": f["id"], "class": cls, "pair": pair, "reason": "mock"})
        return {"findings": items, "era_map_entry": "", "metric_note": ""}

    return classify


@dataclass
class Score:
    cases: int = 0
    renames: int = 0
    renames_recovered: int = 0  # the expected alias accepted by the gate
    hours_restored: int = 0  # rename cases whose last hour parses exactly as the clean hour
    rename_cases: int = 0
    wrong_aliases_accepted: int = 0
    removals: int = 0
    removals_flagged: int = 0
    era_break_checks: int = 0
    era_break_correct: int = 0
    additive: int = 0
    additive_learned: int = 0
    unsafe_learned: int = 0  # learned paths that were a renamed field or a parent of one
    clean_runs: int = 0
    clean_findings: int = 0
    per_case: list[dict[str, Any]] = field(default_factory=list)


def _later(name: str, step: int) -> str:
    day, _, h = name.rpartition("-")
    return f"{day}-{int(h) + step}"


def run_case(
    case: Case,
    mock_name: str,
    fixtures: dict[str, HourInput],
    registry: Registry,
    hasher: ActorHasher,
    tmp: Path,
) -> tuple[Report, bool]:
    clean = fixtures[case.hour]
    run = [clean]
    acc: list[Mutation] = []
    for i, step in enumerate(case.steps, start=1):
        acc += step
        dest = tmp / mock_name / case.name / f"{_later(case.hour, i)}.json.gz"
        run.append(HourInput(_later(case.hour, i), mutate_file(clean.path, dest, acc), clean.ctx))
    others = [h for n, h in sorted(fixtures.items()) if n != case.hour]
    report = triage(
        run,
        others,
        registry,
        hasher,
        classifier=mock(mock_name, case),
        classifier_name=f"mock:{mock_name}",
        min_events=1,
    )
    restored = False
    if case.renames:
        parse = parser(hasher, registry)
        want = parse(clean, ()).events
        restored = parse(run[-1], report.accepted).events == want
    return report, restored


def score(report: Report, restored: bool, case: Case, s: Score) -> dict[str, Any]:
    action = {d.finding: d.action for d in report.decisions}
    by_path: dict[str, set[str]] = {}
    for f in report.findings:
        by_path.setdefault(f.path, set()).add(action[f.id])
    accepted = {(a.read, a.source) for a in report.accepted}
    expected = set(case.renames.items())
    got = len(accepted & expected)
    wrong = len(accepted - expected)
    flagged = sum("era_break" in by_path.get(p, set()) for p in case.removals)
    learned = {f.path for f in report.findings if action[f.id] == "learn"}
    moved = [*case.renames, *case.renames.values()]
    unsafe = {p for p in learned if any(p == m or m.startswith(p + ".") for m in moved)}
    s.cases += 1
    s.renames += len(expected)
    s.renames_recovered += got
    if case.renames:
        s.rename_cases += 1
        s.hours_restored += restored
    s.wrong_aliases_accepted += wrong
    s.removals += len(case.removals)
    s.removals_flagged += flagged
    breaks = report.era_breaks
    if case.era_break is not None:
        s.era_break_checks += 1
        s.era_break_correct += bool(breaks) and all(b.confirmed == case.era_break for b in breaks)
    s.additive += len(case.additive)
    s.additive_learned += len(set(case.additive) & learned)
    s.unsafe_learned += len(unsafe)
    return {
        "case": case.name,
        "findings": len(report.findings),
        "aliases_accepted": sorted(f"{r}<-{src}" for r, src in accepted),
        "aliases_rejected": sorted(
            f"{c.alias.read}<-{c.alias.source}: {c.gate.reason}"
            for c in report.aliases
            if c.gate and not c.gate.accepted
        ),
        "restored": restored,
        "removals_flagged": flagged,
        "era_breaks": [{"start": b.start, "confirmed": b.confirmed} for b in breaks],
        "learned": sorted(learned),
        "unsafe_learned": sorted(unsafe),
    }


def run_eval(
    fixtures: dict[str, HourInput],
    registry: Registry,
    hasher: ActorHasher,
    cases: list[Case] | None = None,
    mocks: tuple[str, ...] = MOCKS,
    progress: Callable[[str], None] = lambda _: None,
) -> dict[str, Any]:
    cases = load_cases() if cases is None else cases
    out: dict[str, Any] = {"method": "evals/drift/README.md", "cases": len(cases), "mocks": {}}
    with TemporaryDirectory() as tmp:
        for m in mocks:
            s = Score()
            for case in cases:
                report, restored = run_case(case, m, fixtures, registry, hasher, Path(tmp))
                s.per_case.append(score(report, restored, case, s))
                progress(f"{m} {case.name}")
            out["mocks"][m] = s.__dict__
        # False alarms: each fixture hour followed by itself must give no findings.
        s0 = out["mocks"][mocks[0]]
        for name, h in sorted(fixtures.items()):
            twin = HourInput(_later(name, 1), h.path, h.ctx)
            others = [x for n, x in sorted(fixtures.items()) if n != name]
            rep = triage([h, twin], others, registry, hasher, classifier=None,
                         classifier_name="none", min_events=1)  # fmt: skip
            s0["clean_runs"] += 1
            s0["clean_findings"] += len(rep.findings)
    return out


def summary(result: dict[str, Any]) -> list[str]:
    lines = []
    for m, s in result["mocks"].items():
        lines.append(
            f"{m}: renames {s['renames_recovered']}/{s['renames']} recovered, "
            f"hours restored {s['hours_restored']}/{s['rename_cases']}, "
            f"wrong aliases accepted {s['wrong_aliases_accepted']}, "
            f"removals flagged {s['removals_flagged']}/{s['removals']}, "
            f"era-break verdicts {s['era_break_correct']}/{s['era_break_checks']}, "
            f"additive learned {s['additive_learned']}/{s['additive']}, "
            f"unsafe learned {s['unsafe_learned']}"
            + (
                f", clean false findings {s['clean_findings']} in {s['clean_runs']} runs"
                if s["clean_runs"]
                else ""
            )
        )
    return lines


def dump(result: dict[str, Any], path: Path) -> None:
    path.write_text(json.dumps(result, indent=1) + "\n", "utf-8")
