"""Drift triage: a model labels drift findings, code decides what happens (F6, ADR-100).

Findings come from two places:
- the drift registry (`parsers/drift.py`): unknown event types, fields and JSON types;
- read paths gone missing: a path the parser reads (`parsers/read_paths.py`) that earlier
  hours of the same era had for an event type, absent from a later hour with at least
  `min_events` events of that type. The registry alone cannot see a removal, since it only
  fails on what is new.

The model sees key paths, JSON type names and whether the parser reads each path; never a
value. It labels each finding `additive_unread`, `rename` (with the paired path), `removal` or
`other`, and may draft an era-map entry. Code then decides:
- an unknown field or type on a path the parser does not read is learned into the registry
  (as `learn-drift` does) unless the model labels it otherwise, a read path of the same event
  type is missing (it may be the renamed field), or its hour has era-shape drift;
- a rename becomes an alias candidate only when it pairs a missing read path with an unknown
  path of the same era and event type whose JSON types the read path already allows; it is
  accepted only when re-parsing every stored fixture hour and every hour of the run changes
  nothing except filling empty values in hours that hold the new path (no-regression gate);
- missing read paths left over are suspected era breaks: confirmed only when every one of
  them in an era starts at the same hour and stays missing in every later hour.
Everything but the learned additions is a reviewed change: `branch()` writes it to a new git
branch with an ADR draft, never to main.
"""

import json
import re
import subprocess
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from keystone.llm import prose
from keystone.llm.prompt import data_block
from keystone.parsers.aliases import Alias, save_aliases
from keystone.parsers.drift import ENVELOPE, DriftFinding, Registry
from keystone.parsers.gharchive import FileContext, ParseResult, parse_file
from keystone.parsers.models import EventRow
from keystone.parsers.mutate import Mutation, mutate_file
from keystone.parsers.privacy import ActorHasher
from keystone.parsers.read_paths import READ_AT_DEPTH, at_depth
from keystone.paths import REPO_ROOT

FEATURE = "drift_triage"
PROMPT_VERSION = "drift-triage-1"
CLASSES = ("additive_unread", "rename", "removal", "other")
UNKNOWN_KINDS = ("unknown_field", "unknown_type")
DEFAULT_MIN_EVENTS = 20
# Where the parsed columns are read downstream (metric version bumps are drafted from these).
CONSUMER_GLOBS = ("src/keystone/rollup/sql/*.sql", "dbt/models/**/*.sql")

SYSTEM = (
    "You triage schema drift in GH Archive event records for a data pipeline. Each finding "
    "has an id, a kind (unknown_field, unknown_type, unknown_event_type, era_shape, or "
    "missing_read: a key path the parser reads that earlier hours had and this hour lacks), "
    "an event type scope (_envelope means outside the payload, for every type), a dotted key "
    "path, its JSON type names, and whether the parser reads it. You never see values.\n"
    "Label every finding with exactly one class:\n"
    "- additive_unread: a new key or type on a path the parser does not read;\n"
    "- rename: the same field under a new name or parent; set pair to the path of the other "
    "side (for a missing_read finding, the new path; for an unknown_field, the read path it "
    "replaces). Only pair findings of the same scope;\n"
    "- removal: a read path that is gone with no replacement;\n"
    "- other: anything else, or when unsure.\n"
    "pair is an empty string unless the class is rename. reason: at most 20 words.\n"
    "era_map_entry: when there are removals, a short neutral note for a schema era map saying "
    "which key paths are absent and for which event types, from the facts only; otherwise an "
    "empty string. metric_note: likewise, which parsed fields lose their source. No "
    "predictions, no people, no links, digits only for numbers. Answer with JSON only."
)

ANSWER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["findings", "era_map_entry", "metric_note"],
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "class", "pair", "reason"],
                "properties": {
                    "id": {"type": "string"},
                    "class": {"type": "string", "enum": list(CLASSES)},
                    "pair": {"type": "string"},
                    "reason": {"type": "string"},
                },
            },
        },
        "era_map_entry": {"type": "string"},
        "metric_note": {"type": "string"},
    },
}

# facts (paths and types only) -> the model's answer as parsed JSON
Classifier = Callable[[dict[str, Any]], dict[str, Any]]


@dataclass(frozen=True)
class HourInput:
    name: str  # YYYY-MM-DD-H, sorts with the hour once zero-padded (see `order`)
    path: Path
    ctx: FileContext


def order(name: str) -> tuple[str, int]:
    day, _, h = name.rpartition("-")
    return day, int(h)


@dataclass
class HourShape:
    name: str
    era: str
    events: Counter[str]
    paths: dict[str, dict[str, set[str]]]  # scope -> path -> JSON types seen
    drift: list[DriftFinding]
    quarantined: int

    @property
    def era_shape(self) -> bool:
        return any(f.kind == "era_shape" for f in self.drift)

    def scope_events(self, scope: str) -> int:
        return sum(self.events.values()) if scope == ENVELOPE else self.events.get(scope, 0)


def shape_of(name: str, era: str, result: ParseResult) -> HourShape:
    paths: dict[str, dict[str, set[str]]] = defaultdict(dict)
    for scope, path, jtype in result.observer.seen:
        paths[scope].setdefault(path, set()).add(jtype)
    return HourShape(
        name=name,
        era=era,
        events=Counter(result.observer.event_types),
        paths=dict(paths),
        drift=list(result.drift),
        quarantined=len(result.quarantine),
    )


@dataclass
class Finding:
    id: str
    era: str
    kind: str  # unknown_field | unknown_type | unknown_event_type | era_shape | missing_read
    scope: str
    path: str
    types: list[str]
    read: bool
    hours: list[str]

    def key(self) -> tuple[str, str, str, str]:
        return (self.era, self.kind, self.scope, self.path)

    def fact(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "scope": self.scope,
            "path": self.path,
            "json_types": self.types,
            "read_by_parser": self.read,
        }


def read_set(aliases: Sequence[Alias]) -> frozenset[str]:
    """Read paths at registry depth, plus the source paths of accepted aliases."""
    return READ_AT_DEPTH | {at_depth(a.source) for a in aliases}


def collect(
    shapes: Sequence[HourShape],
    registry: Registry,
    *,
    min_events: int = DEFAULT_MIN_EVENTS,
    aliases: Sequence[Alias] = (),
) -> list[Finding]:
    """Registry findings and missing read paths over hours sorted by time."""
    read = read_set(aliases)
    found: dict[tuple[str, str, str, str], Finding] = {}

    def add(era: str, kind: str, scope: str, path: str, types: set[str], hour: str) -> None:
        key = (era, kind, scope, path)
        f = found.get(key)
        if f is None:
            f = found[key] = Finding("", era, kind, scope, path, [], path in read, [])
        f.types = sorted(set(f.types) | types)
        if hour not in f.hours:
            f.hours.append(hour)

    before: dict[tuple[str, str], dict[str, set[str]]] = defaultdict(dict)  # (era, scope)
    for s in sorted(shapes, key=lambda s: order(s.name)):
        for d in s.drift:
            observed = s.paths.get(d.scope, {}).get(d.path, set()) - {"null"}
            add(s.era, d.kind, d.scope, d.path, observed, s.name)
        for scope in sorted(set(s.paths) | {k[1] for k in before if k[0] == s.era}):
            if s.scope_events(scope) < min_events:
                continue
            here = s.paths.get(scope, {})
            for path, types in sorted(before[(s.era, scope)].items()):
                if path in read and path not in here:
                    add(s.era, "missing_read", scope, path, types - {"null"}, s.name)
        for scope, paths in s.paths.items():
            known = before[(s.era, scope)]
            for path, types in paths.items():
                known.setdefault(path, set()).update(types)
    out = sorted(found.values(), key=lambda f: (f.era, f.kind, f.scope, f.path))
    for i, f in enumerate(out, start=1):
        f.id = f"f{i}"
    return out


@dataclass(frozen=True)
class Label:
    cls: str
    pair: str
    reason: str


def read_labels(answer: dict[str, Any], findings: Sequence[Finding]) -> dict[str, Label]:
    """The model's labels by finding id; anything malformed becomes `other`."""
    ids = {f.id for f in findings}
    out: dict[str, Label] = {}
    items = answer.get("findings") if isinstance(answer, dict) else None
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or item.get("id") not in ids:
            continue
        cls = item.get("class")
        pair = item.get("pair")
        reason = item.get("reason")
        out[str(item["id"])] = Label(
            cls if cls in CLASSES else "other",
            pair if isinstance(pair, str) and cls == "rename" else "",
            reason[:200] if isinstance(reason, str) else "",
        )
    return out


@dataclass
class GateResult:
    accepted: bool
    reason: str
    hours_checked: int = 0
    rows_filled: int = 0
    lines_rescued: int = 0


@dataclass
class AliasCandidate:
    alias: Alias
    finding: str  # the missing_read finding id
    source_finding: str
    gate: GateResult | None = None


@dataclass
class EraBreak:
    era: str
    start: str | None
    confirmed: bool
    reason: str
    fields: list[dict[str, str]]
    columns: list[str] = field(default_factory=list)
    consumers: list[str] = field(default_factory=list)
    draft: str = ""
    metric_note: str = ""


@dataclass
class Decision:
    finding: str
    action: str  # learn | alias | alias_source | era_break | review
    label: str
    note: str


@dataclass
class Report:
    classifier: str
    hours: list[str]
    findings: list[Finding]
    decisions: list[Decision]
    aliases: list[AliasCandidate]
    era_breaks: list[EraBreak]
    model_error: str = ""

    def by_action(self, action: str) -> list[Finding]:
        ids = {d.finding for d in self.decisions if d.action == action}
        return [f for f in self.findings if f.id in ids]

    @property
    def accepted(self) -> list[Alias]:
        return [c.alias for c in self.aliases if c.gate is not None and c.gate.accepted]

    @property
    def needs_review(self) -> bool:
        return any(d.action != "learn" for d in self.decisions)

    def to_json(self) -> dict[str, Any]:
        return {
            "classifier": self.classifier,
            "prompt_version": PROMPT_VERSION,
            "hours": self.hours,
            "model_error": self.model_error,
            "findings": [asdict(f) for f in self.findings],
            "decisions": [asdict(d) for d in self.decisions],
            "aliases": [
                {**c.alias.model_dump(), "finding": c.finding, "source_finding": c.source_finding}
                | ({"gate": asdict(c.gate)} if c.gate else {})
                for c in self.aliases
            ],
            "era_breaks": [asdict(b) for b in self.era_breaks],
        }


Parse = Callable[[HourInput, Sequence[Alias]], ParseResult]


def parser(hasher: ActorHasher, registry: Registry) -> Parse:
    def run(h: HourInput, aliases: Sequence[Alias]) -> ParseResult:
        return parse_file(h.path, h.ctx, hasher, registry, tuple(aliases))

    return run


def gate(
    alias: Alias,
    base: Sequence[Alias],
    hours: Sequence[HourInput],
    shapes: dict[str, HourShape],
    parse: Parse,
) -> GateResult:
    """Accept an alias only when it changes nothing but empty values in hours that hold its
    source path, and fills at least one. Every hour given is parsed with and without it."""
    res = GateResult(False, "", 0, 0, 0)
    for h in hours:
        res.hours_checked += 1
        a = parse(h, base)
        b = parse(h, [*base, alias])
        if a.events == b.events and a.quarantine == b.quarantine:
            continue
        s = shapes.get(h.name)
        if s is None or alias.source not in s.paths.get(alias.scope, {}):
            res.reason = f"changes {h.name}, which does not hold {alias.source}"
            return res
        before = {e.source_line: e for e in a.events}
        q_before = {q.source_line for q in a.quarantine}
        q_after = {q.source_line for q in b.quarantine}
        if not q_after <= q_before:
            res.reason = f"quarantines lines in {h.name} that parsed without it"
            return res
        for row in b.events:
            old = before.get(row.source_line)
            if old is None:
                res.lines_rescued += 1
                continue
            changed = _changed(old, row)
            if any(getattr(old, c) is not None for c in changed):
                res.reason = f"overwrites a parsed value in {h.name} ({sorted(changed)[0]})"
                return res
            res.rows_filled += bool(changed)
        if len(b.events) < len(a.events):
            res.reason = f"drops rows in {h.name}"
            return res
    if res.rows_filled == 0 and res.lines_rescued == 0:
        res.reason = "fills nothing in any hour"
        return res
    res.accepted = True
    res.reason = f"fills {res.rows_filled} rows, rescues {res.lines_rescued} lines, nothing else"
    return res


def _changed(a: EventRow, b: EventRow) -> set[str]:
    return {k for k in EventRow.model_fields if getattr(a, k) != getattr(b, k)}


def _types_fit(source: Finding, read_types: set[str]) -> bool:
    return bool(source.types) and set(source.types) <= read_types


def decide(
    findings: list[Finding],
    labels: dict[str, Label],
    shapes: dict[str, HourShape],
) -> tuple[list[Decision], list[AliasCandidate]]:
    """Code's rules (module docstring). Gate results come later; candidates are proposals."""
    decisions: dict[str, Decision] = {}
    missing_scopes = {(f.era, f.scope) for f in findings if f.kind == "missing_read"}
    shape_hours = {name for name, s in shapes.items() if s.era_shape}
    by_path: dict[tuple[str, str, str], list[Finding]] = defaultdict(list)
    for f in findings:
        by_path[(f.era, f.scope, f.path)].append(f)

    def label(f: Finding) -> Label:
        return labels.get(f.id, Label("", "", ""))

    candidates: list[AliasCandidate] = []
    used_sources: set[str] = set()
    pair_notes: dict[str, str] = {}
    for f in findings:
        if f.kind != "missing_read":
            continue
        lab = label(f)
        pairs = [lab.pair] if lab.cls == "rename" and lab.pair else []
        # the rename may be labelled on the other side only
        pairs += [
            g.path
            for g in findings
            if g.kind == "unknown_field"
            and (g.era, g.scope) == (f.era, f.scope)
            and label(g).cls == "rename"
            and label(g).pair == f.path
        ]
        for pair in dict.fromkeys(pairs):
            src = next(
                (g for g in by_path.get((f.era, f.scope, pair), []) if g.kind == "unknown_field"),
                None,
            )
            if src is None or src.read or src.id in used_sources:
                pair_notes[f.id] = f"pair {pair!r} is not an unread new path of this event type"
                continue
            if not _types_fit(src, set(f.types)):
                pair_notes[f.id] = f"pair {pair!r} has types {src.types}, the read path {f.types}"
                continue
            try:
                alias = Alias(era=f.era, scope=f.scope, read=f.path, source=src.path)
            except ValueError:
                pair_notes[f.id] = f"pair {pair!r} is not a plain key path"
                continue
            used_sources.add(src.id)
            candidates.append(AliasCandidate(alias, f.id, src.id))
    for c in candidates:
        decisions[c.finding] = Decision(c.finding, "alias", "rename", "alias candidate")
        decisions[c.source_finding] = Decision(
            c.source_finding, "alias_source", "rename", f"source for {c.alias.read}"
        )
    for f in findings:
        if f.id in decisions:
            continue
        lab = label(f)
        cls = lab.cls or "unlabelled"
        if f.kind == "missing_read":
            note = pair_notes.get(f.id, "read path missing")
            decisions[f.id] = Decision(f.id, "era_break", cls, note)
        elif f.kind in UNKNOWN_KINDS and not f.read:
            if lab.cls not in ("", "additive_unread"):
                note = f"model labelled it {lab.cls}"
            elif (f.era, f.scope) in missing_scopes or (
                f.scope == ENVELOPE and any(e == f.era for e, _ in missing_scopes)
            ):
                note = "a read path of this event type is missing"
            elif set(f.hours) & shape_hours:
                note = "its hour has era-shape drift"
            else:
                decisions[f.id] = Decision(f.id, "learn", cls, "additive, not read")
                continue
            decisions[f.id] = Decision(f.id, "review", cls, note)
        else:
            decisions[f.id] = Decision(f.id, "review", cls, f"{f.kind} on a read path or type")
    return [decisions[f.id] for f in findings], candidates


def era_breaks(
    removals: Sequence[Finding], shapes: Sequence[HourShape], min_events: int
) -> list[EraBreak]:
    """Per era: confirmed when every removal starts at one hour and stays missing after it."""
    out: list[EraBreak] = []
    by_era: dict[str, list[Finding]] = defaultdict(list)
    for f in removals:
        by_era[f.era].append(f)
    for era, fs in sorted(by_era.items()):
        ordered = [s for s in sorted(shapes, key=lambda s: order(s.name)) if s.era == era]
        starts: set[str] = set()
        reasons: list[str] = []
        for f in fs:
            hours = sorted(f.hours, key=order)
            first = hours[0]
            starts.add(first)
            later = [
                s.name
                for s in ordered
                if order(s.name) > order(first) and s.scope_events(f.scope) >= min_events
            ]
            back = [h for h in later if h not in f.hours]
            if not later:
                reasons.append(f"no hour after {first} with {f.scope} events to show it stays")
            elif back:
                reasons.append(f"{f.scope} {f.path} is back in {back[0]}")
        if len(starts) > 1:
            reasons.append("removals start at different hours: " + ", ".join(sorted(starts)))
        start = min(starts, key=order)
        fields = [{"scope": f.scope, "path": f.path} for f in fs]
        if reasons:
            out.append(EraBreak(era, start, False, "; ".join(reasons), fields))
        else:
            out.append(EraBreak(era, start, True, f"all removals start at {start}", fields))
    return out


def columns_fed(
    path: str, scope: str, hours: Sequence[HourInput], shapes: dict[str, HourShape], parse: Parse
) -> list[str]:
    """Parsed columns that change when `path` is removed from hours that hold it."""
    from tempfile import TemporaryDirectory

    cols: set[str] = set()
    with TemporaryDirectory() as tmp:
        for h in hours:
            s = shapes.get(h.name)
            if s is None or path not in s.paths.get(scope, {}):
                continue
            cut = mutate_file(h.path, Path(tmp) / h.path.name, [Mutation("remove", scope, path)])
            a = {e.source_line: e for e in parse(h, ()).events}
            for row in parse(HourInput(h.name, cut, h.ctx), ()).events:
                if row.source_line in a:
                    cols |= _changed(a[row.source_line], row)
    return sorted(cols)


def consumers(columns: Sequence[str], root: Path = REPO_ROOT) -> list[str]:
    """Rollup SQL and dbt models that name any of the columns (word match)."""
    if not columns:
        return []
    pat = re.compile(r"\b(?:" + "|".join(re.escape(c) for c in columns) + r")\b")
    hits = []
    for glob in CONSUMER_GLOBS:
        for p in sorted(root.glob(glob)):
            if pat.search(p.read_text("utf-8")):
                hits.append(p.relative_to(root).as_posix())
    return hits


def _checked(text: str, facts: dict[str, Any]) -> str:
    """Model text only when it passes the shared wording and number checks, else empty."""
    text = text.strip()
    if not text or prose.wording(text) or prose.numbers(text, facts):
        return ""
    return text


def template_draft(b: EraBreak) -> str:
    fields = ", ".join(f"`{f['path']}` ({f['scope']})" for f in b.fields)
    return (
        f"Suspected era break in {b.era} from {b.start}: read paths absent: {fields}. "
        f"Parsed columns without a source: {', '.join(b.columns) or 'none found'}."
    )


def triage(
    run: Sequence[HourInput],
    fixtures: Sequence[HourInput],
    registry: Registry,
    hasher: ActorHasher,
    *,
    classifier: Classifier | None,
    classifier_name: str,
    base_aliases: Sequence[Alias] = (),
    min_events: int = DEFAULT_MIN_EVENTS,
    root: Path = REPO_ROOT,
) -> Report:
    parse = parser(hasher, registry)
    shapes: dict[str, HourShape] = {}
    for h in [*fixtures, *run]:
        shapes[h.name] = shape_of(h.name, h.ctx.era, parse(h, base_aliases))
    run_shapes = [shapes[h.name] for h in run]
    findings = collect(run_shapes, registry, min_events=min_events, aliases=base_aliases)
    report = Report(classifier_name, [h.name for h in run], findings, [], [], [])
    if not findings:
        return report
    answer: dict[str, Any] = {}
    if classifier is not None:
        try:
            answer = classifier({"findings": [f.fact() for f in findings]})
        except Exception as exc:  # no model, budget, transport: code's rules still apply
            from keystone.llm.chain import WouldCost

            if isinstance(exc, WouldCost):
                raise  # $0 only: a possible charge is a hard stop, never a skipped model
            report.model_error = f"{type(exc).__name__}: {exc}"[:300]
    labels = read_labels(answer, findings)
    report.decisions, report.aliases = decide(findings, labels, shapes)
    everything = [*fixtures, *run]
    accepted: list[Alias] = list(base_aliases)
    for c in report.aliases:
        c.gate = gate(c.alias, accepted, everything, shapes, parse)
        if c.gate.accepted:
            accepted.append(c.alias)
    by_id = {d.finding: d for d in report.decisions}
    for c in report.aliases:  # a rejected alias leaves a missing read path: a removal
        if c.gate is not None and not c.gate.accepted:
            by_id[c.finding].action = "era_break"
            by_id[c.finding].note = f"alias rejected: {c.gate.reason}"
            by_id[c.source_finding].action = "review"
            by_id[c.source_finding].note = "its alias was rejected"
    removals = report.by_action("era_break")
    report.era_breaks = era_breaks(removals, run_shapes, min_events)
    for b in report.era_breaks:
        for f in b.fields:
            b.columns = sorted(
                set(b.columns) | set(columns_fed(f["path"], f["scope"], everything, shapes, parse))
            )
        b.consumers = consumers(b.columns, root)
        facts: dict[str, Any] = {
            "era": b.era,
            "start": b.start,
            "fields": b.fields,
            "columns": b.columns,
        }
        b.draft = _checked(str(answer.get("era_map_entry", "")), facts) or template_draft(b)
        b.metric_note = _checked(str(answer.get("metric_note", "")), facts)
    return report


def learn(report: Report, registry: Registry, actions: Sequence[str] = ("learn",)) -> int:
    """Add unknown fields and types on unread paths with the given actions to the registry;
    returns the number of new entries. Read paths are never learned here."""
    added = 0
    for f in report.findings:
        dec = next(d for d in report.decisions if d.finding == f.id)
        if dec.action not in actions or f.kind not in UNKNOWN_KINDS or f.read:
            continue
        types = registry.setdefault(f.era, {}).setdefault(f.scope, {}).setdefault(f.path, [])
        for t in f.types or ["null"]:
            if t not in types:
                types.append(t)
                added += 1
    return added


def draft_markdown(report: Report) -> str:
    """The ADR draft for a reviewed change: facts from code, notes from the model if checked."""
    lines = [
        "# Drift triage: ADR draft (number it when merging)",
        "",
        f"- Hours: {', '.join(report.hours)}",
        f"- Classifier: {report.classifier} (prompt {PROMPT_VERSION})"
        + (f"; model error: {report.model_error}" if report.model_error else ""),
        "",
        "## Findings",
        "",
        "| id | era | kind | scope | path | types | read | action | label | note |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    dec = {d.finding: d for d in report.decisions}
    for f in report.findings:
        d = dec[f.id]
        lines.append(
            f"| {f.id} | {f.era} | {f.kind} | {f.scope} | `{f.path}` | {'/'.join(f.types)} | "
            f"{'yes' if f.read else 'no'} | {d.action} | {d.label} | {d.note} |"
        )
    if report.aliases:
        lines += ["", "## Aliases (no-regression gate)", ""]
        for c in report.aliases:
            g = c.gate
            verdict = ("accepted" if g.accepted else "rejected") if g else "not run"
            reason = g.reason if g else ""
            lines.append(
                f"- {c.alias.era} {c.alias.scope}: `{c.alias.read}` <- `{c.alias.source}`: "
                f"{verdict} ({reason}; {g.hours_checked if g else 0} hours re-parsed)"
            )
    for b in report.era_breaks:
        lines += [
            "",
            f"## Suspected era break, {b.era}",
            "",
            f"- Start: {b.start}; {'confirmed' if b.confirmed else 'not confirmed'}: {b.reason}",
            f"- Columns without a source: {', '.join(b.columns) or 'none found'}",
            f"- Readers to version (new metric version at the break, docs/era-map.md): "
            f"{', '.join(b.consumers) or 'none found'}",
            "",
            "Draft era-map entry:",
            "",
            f"> {b.draft}",
        ]
        if b.metric_note:
            lines += ["", f"Metric note: {b.metric_note}"]
    return "\n".join(lines) + "\n"


def write(report: Report, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(json.dumps(report.to_json(), indent=1), "utf-8")
    (out_dir / "adr-draft.md").write_text(draft_markdown(report), "utf-8")
    return out_dir


class BranchRefused(RuntimeError):
    """The reviewed change cannot be written as a branch (main, dirty tree, name taken)."""


PROTECTED = frozenset({"main", "master"})


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def branch(
    report: Report,
    repo: Path,
    name: str,
    *,
    registry: Registry,
    registry_path: Path,
    aliases: Sequence[Alias],
    aliases_path: Path,
    stamp: str | None = None,
) -> str:
    """Commit the reviewed change on a new branch `name`, then return to the current branch.
    Holds: accepted aliases, registry entries for alias sources and held unread additions, and
    the ADR draft (`docs/drafts/`). Never commits to main; refuses a dirty tree."""
    if name.lower() in PROTECTED or name.startswith("-"):
        raise BranchRefused(f"refusing branch name {name!r}")
    if _git(repo, "status", "--porcelain"):
        raise BranchRefused("the working tree has changes; commit or set them aside first")
    if _git(repo, "branch", "--list", name):
        raise BranchRefused(f"branch {name!r} exists")
    current = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    back = (
        ["switch", current]
        if current != "HEAD"
        else ["switch", "--detach", _git(repo, "rev-parse", "HEAD")]
    )  # noqa: E501
    stamp = stamp or datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    _git(repo, "switch", "-c", name)
    draft = repo / "docs" / "drafts" / f"drift-triage-{stamp}.md"
    try:
        learn(report, registry, ("alias_source", "review"))
        from keystone.parsers.drift import save_registry

        save_registry(registry, registry_path)
        save_aliases([*aliases, *report.accepted], aliases_path)
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text(draft_markdown(report), "utf-8")
        _git(repo, "add", "--", str(registry_path), str(aliases_path), str(draft))
        _git(
            repo,
            "commit",
            "-m",
            f"fix: drift triage {stamp}: aliases and registry, ADR draft (review before merge)",
        )
    except Exception:
        _git(repo, "reset", "--hard", "HEAD")  # the tree was clean: drop only what we wrote
        draft.unlink(missing_ok=True)
        _git(repo, *back)
        _git(repo, "branch", "-D", name)  # a failed run leaves no branch behind
        raise
    _git(repo, *back)
    return name


class NoModel(RuntimeError):
    """The drift_triage feature is switched off or no model key is set."""


def chain_classifier(root: Path) -> Classifier:
    """The shared free chain (ADR-094) as a classifier; raises NoModel when it cannot run."""
    from keystone.llm.chain import Chain

    chain = Chain(FEATURE, root)
    if not chain.cfg.feature(FEATURE).enabled:
        raise NoModel(f"{FEATURE} is switched off in config/llm.yml")
    if not chain.configured():
        raise NoModel("no language-model key is set (GROQ_API_KEY, OPENROUTER_API_KEY)")

    def classify(facts: dict[str, Any]) -> dict[str, Any]:
        got = chain.complete(SYSTEM, data_block(facts, "findings"), json_schema=ANSWER_SCHEMA)
        from keystone.llm.chain import strip_reasoning

        parsed = json.loads(strip_reasoning(got.text))
        return parsed if isinstance(parsed, dict) else {}

    return classify
