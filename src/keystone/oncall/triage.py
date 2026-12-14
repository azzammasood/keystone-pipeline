"""Triage one failed job (ADR-099): code gathers, signatures decide, the model only fills gaps.

1. Code gathers the failing step's output from the masked Actions log (`logs.py`) and the
   failing stage from the run log (`telemetry/runlog.py`): its status, seconds, counts and a
   few scalar details.
2. Code matches the catalog's signatures over the failing step's output, in catalog order. A
   match is the answer, with the matching line as evidence; no model is asked.
3. Only when nothing matches is the model asked (feature `oncall` in `config/llm.yml`, the
   free chain). It sees the cause ids and descriptions, the stage and the last log lines, all
   passed as quoted data (`data_block`), and answers a cause id or `unknown` plus one evidence
   line.
4. Code decides: an id outside the catalog, or an evidence line that does not occur verbatim in
   one of the log lines the model was shown, makes the answer `unknown`. A log that names a
   catalog id is not sent at all (a line written to steer the model).

The note is short markdown for the failure issue. It holds the cause, the evidence line, the
runbook line, the failing step and stage numbers: all from the public, masked log or the
pipeline's own counters, never people.
"""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from keystone import jsonio
from keystone.llm.chain import LlmError, WouldCost
from keystone.llm.prompt import data_block
from keystone.oncall import catalog as catmod
from keystone.oncall import logs
from keystone.telemetry import runlog

PROMPT_VERSION = "oncall-1"
TAIL_LINES = 60  # failing-step lines shown to the model
NOTE_TAIL = 12  # lines quoted in the note
MIN_EVIDENCE = 8  # characters: an evidence line shorter than this proves nothing
# Lines every failed step ends with: they show that it failed, never why.
GENERIC = re.compile(r"^##\[error\]Process completed with exit code \d+\.?$")
MAX_LINE = 400  # characters per log line passed on (long lines are cut)

Method = Literal["signature", "model", "none"]

SYSTEM = (
    "You triage a failed GitHub Actions job of a data pipeline. Pick the one cause from the "
    "catalog in the data that the log shows, or 'unknown' when no cause fits or the log does "
    "not show it. Copy one evidence line exactly, character for character, from log_tail: the "
    "line that shows the cause. Do not guess, do not combine lines, do not invent a cause. "
    "With 'unknown', copy the line that best shows the failure, or an empty string. Answer "
    'only JSON: {"cause": "<id or unknown>", "evidence": "<one line from log_tail>"}.'
)


class Answer(Protocol):
    @property
    def text(self) -> str: ...
    @property
    def model(self) -> str: ...


class Completer(Protocol):
    """`keystone.llm.chain.Chain`, or a mock in tests and the eval."""

    def complete(
        self,
        system: str,
        user: str,
        *,
        json_schema: dict[str, Any] | None = None,
        max_tokens: int = 4000,
    ) -> Answer: ...


@dataclass(frozen=True)
class StageFacts:
    stage: str
    service: str
    status: str
    seconds: float
    records_in: int | None
    records_out: int | None
    bytes_in: int | None
    bytes_out: int | None
    detail: dict[str, Any] = field(default_factory=dict)

    def line(self) -> str:
        parts = [f"`{self.stage}` ({self.service}) {self.status} after {self.seconds:.1f} s"]
        for name in ("records_in", "records_out", "bytes_in", "bytes_out"):
            v = getattr(self, name)
            if v is not None:
                parts.append(f"{name} {v:,}")
        parts += [f"{k} {v}" for k, v in self.detail.items()]
        return ", ".join(parts)


@dataclass(frozen=True)
class Triage:
    cause: str
    method: Method
    evidence: str
    step: str
    stage: StageFacts | None
    tail: list[str]
    note_reason: str = ""  # why the answer is unknown, or which model answered
    model: str = ""


def _scalar_detail(detail: dict[str, Any], limit: int = 8) -> dict[str, Any]:
    """Scalars only (counts, flags, short strings): no lists, maps or long text."""
    out: dict[str, Any] = {}
    for k, v in detail.items():
        if isinstance(v, bool | int | float) or (isinstance(v, str) and len(v) <= 80):
            out[k] = v
        if len(out) >= limit:
            break
    return out


def _facts(rec: runlog.StageRecord) -> StageFacts:
    return StageFacts(
        stage=rec.stage,
        service=rec.service,
        status=rec.status,
        seconds=rec.seconds,
        records_in=rec.records_in,
        records_out=rec.records_out,
        bytes_in=rec.bytes_in,
        bytes_out=rec.bytes_out,
        detail=_scalar_detail(rec.detail),
    )


def pick_stage(records: Sequence[runlog.StageRecord], run_id: str = "") -> StageFacts | None:
    """The run's last failed stage, else its last stage. The run is `run_id` when given and
    present, else the last run in the log."""
    if not records:
        return None
    rid = run_id if run_id and any(r.run_id == run_id for r in records) else records[-1].run_id
    run = [r for r in records if r.run_id == rid]
    failed = [r for r in run if r.status == "failed"]
    return _facts((failed or run)[-1])


def stage_from_run_log(path: Path, run_id: str = "") -> StageFacts | None:
    """`path` is runs.jsonl itself or a data root holding telemetry/runs.jsonl."""
    if path.is_dir():
        return pick_stage(runlog.read(path), run_id)
    if not path.exists():
        return None
    recs = [
        runlog.StageRecord(**jsonio.loads(line))
        for line in path.read_bytes().splitlines()
        if line.strip()
    ]
    return pick_stage(recs, run_id)


def stage_from_log(text: str) -> StageFacts | None:
    """The last `oncall-stage:` line a failed job printed (`keystone oncall stage`)."""
    for payload in reversed(logs.stage_lines(text)):
        try:
            d = json.loads(payload)
            got = {k: d.get(k) for k in StageFacts.__dataclass_fields__}
            got["detail"] = {} if got["detail"] is None else got["detail"]
            facts = StageFacts(**got)
        except (ValueError, TypeError, AttributeError):
            continue
        if _valid(facts):
            return facts
    return None


def _valid(f: StageFacts) -> bool:
    """A stage line is printed by our own command, but it is read back from a log: check it."""
    texts = all(isinstance(v, str) and v for v in (f.stage, f.service, f.status))
    secs = isinstance(f.seconds, int | float) and not isinstance(f.seconds, bool)
    counts = all(
        v is None or (isinstance(v, int) and not isinstance(v, bool))
        for v in (f.records_in, f.records_out, f.bytes_in, f.bytes_out)
    )
    return texts and secs and counts and isinstance(f.detail, dict)


def match_signatures(lines: Sequence[str], cat: catmod.Catalog) -> tuple[str, str] | None:
    """(cause id, matching line) for the first cause, in catalog order, with a match."""
    for cause in cat.causes:
        for pat in cause.patterns:
            for line in lines:
                if pat.search(line):
                    return cause.id, line
    return None


def names_a_cause(lines: Sequence[str], cat: catmod.Catalog) -> str:
    """A catalog id written in the log, as a whole word. Real logs never print these ids; a
    line that does may be written to steer the model, so its answer would not be trusted."""
    for c in cat.causes:
        pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(c.id)}(?![A-Za-z0-9_])")
        if any(pat.search(line) for line in lines):
            return c.id
    return ""


def answer_schema(cat: catmod.Catalog) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "cause": {"type": "string", "enum": [*cat.ids, catmod.UNKNOWN]},
            "evidence": {"type": "string"},
        },
        "required": ["cause", "evidence"],
        "additionalProperties": False,
    }


def model_input(
    tail: Sequence[str], step: str, stage: StageFacts | None, cat: catmod.Catalog
) -> str:
    facts: dict[str, Any] = {
        "prompt_version": PROMPT_VERSION,
        "failing_step": step,
        "stage": None if stage is None else stage.__dict__,
        "causes": [{"id": c.id, "description": c.description} for c in cat.causes],
        "log_tail": list(tail),
    }
    return data_block(facts, "failure")


def check_answer(text: str, tail: Sequence[str], cat: catmod.Catalog) -> tuple[str, str, str]:
    """(cause, evidence, reason). Code decides: unknown unless the id is in the catalog and the
    evidence occurs verbatim in a log line the model was shown."""
    try:
        got = json.loads(text)
        cause, evidence = str(got["cause"]), str(got["evidence"]).strip()
    except (ValueError, TypeError, KeyError):
        return catmod.UNKNOWN, "", "model answer was not the JSON asked for"
    # Reasons never quote the model's text: the note goes to a public issue.
    if cause == catmod.UNKNOWN:
        return catmod.UNKNOWN, "", "model found no cause in the catalog"
    if cat.get(cause) is None:
        return catmod.UNKNOWN, "", "model named an id that is not in the catalog"
    if len(evidence) < MIN_EVIDENCE or GENERIC.match(evidence):
        return catmod.UNKNOWN, "", "model gave no usable evidence line"
    if not any(evidence == line.strip() for line in tail):
        return catmod.UNKNOWN, "", "model's evidence is not a whole line of the log"
    return cause, evidence, ""


def triage(
    log_text: str,
    *,
    stage: StageFacts | None = None,
    cat: catmod.Catalog | None = None,
    chain: Completer | None = None,
) -> Triage:
    """Signatures first; the chain (when given) only when none matches."""
    cat = cat or catmod.default()
    section = logs.failing_section(log_text)
    lines = [ln[:MAX_LINE] for ln in section.lines]
    tail = lines[-TAIL_LINES:]
    hit = match_signatures(lines, cat)
    if hit:
        return Triage(hit[0], "signature", hit[1], section.step, stage, tail[-NOTE_TAIL:])
    if not tail:
        return Triage(catmod.UNKNOWN, "none", "", section.step, stage, [], "the log is empty")
    if chain is None:
        return Triage(
            catmod.UNKNOWN,
            "none",
            "",
            section.step,
            stage,
            tail[-NOTE_TAIL:],
            "no signature matched; model not asked",
        )
    named = names_a_cause(tail, cat)
    if named:
        return Triage(
            catmod.UNKNOWN,
            "none",
            "",
            section.step,
            stage,
            tail[-NOTE_TAIL:],
            f"no signature matched; the log names cause id {named!r}, so no model was asked",
        )
    try:
        got = chain.complete(
            SYSTEM,
            model_input(tail, section.step, stage, cat),
            json_schema=answer_schema(cat),
            max_tokens=400,
        )
    except WouldCost as exc:
        reason = f"model chain stopped, not free ($0 only): {exc}"
        return Triage(catmod.UNKNOWN, "none", "", section.step, stage, tail[-NOTE_TAIL:], reason)
    except LlmError as exc:
        reason = f"no signature matched; model unavailable: {str(exc)[:200]}"
        return Triage(catmod.UNKNOWN, "none", "", section.step, stage, tail[-NOTE_TAIL:], reason)
    cause, evidence, why = check_answer(got.text, tail, cat)
    return Triage(
        cause,
        "model",
        evidence,
        section.step,
        stage,
        tail[-NOTE_TAIL:],
        why or "no signature matched; cause named by the model, evidence checked in the log",
        got.model,
    )


def _fence(lines: Sequence[str]) -> str:
    body = "\n".join(ln.replace("```", "'''") for ln in lines)
    return f"```text\n{body}\n```"


def render(t: Triage, job: str = "", cat: catmod.Catalog | None = None) -> str:
    cat = cat or catmod.default()
    cause = cat.get(t.cause)
    head = f"### On-call triage{f': {job}' if job else ''}"
    out = [head, ""]
    if cause is None:
        out.append(f"**Cause:** `unknown` ({t.note_reason or 'no cause matched'})")
    else:
        how = (
            "signature match"
            if t.method == "signature"
            else f"named by model `{t.model}`, evidence checked verbatim"
        )
        out += [
            f"**Cause:** `{cause.id}` ({how}): {cause.description}",
            f"**Runbook:** {cause.runbook}",
        ]
    if t.evidence:
        out += ["**Evidence** (from the log):", _fence([t.evidence])]
    if t.step:
        out.append(f"**Failing step:** `{t.step[:120].replace('`', "'")}`")
    if t.stage is not None:
        out.append(f"**Stage:** {t.stage.line()}")
    if t.tail:
        out += [
            "",
            f"<details><summary>Last {len(t.tail)} lines of the failing step</summary>",
            "",
            _fence(t.tail),
            "",
            "</details>",
        ]
    out += [
        "",
        "_keystone oncall triage (ADR-099): signals from the masked log, not a diagnosis; "
        "check before acting._",
    ]
    return "\n".join(out) + "\n"
