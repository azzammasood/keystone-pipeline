"""Labelling one OSV advisory: the model proposes, code decides (F2, ADR-096).

The model picks one class from `CLASSES` and quotes an evidence span from the advisory text.
Code then decides:
- the answer must be JSON with a listed class; anything else is `unparseable`;
- `unclear` is never a label;
- the evidence must occur in the advisory text verbatim (runs of whitespace may differ, nothing
  else may), at least `MIN_SPAN` characters long; its offsets are found by code, never taken
  from the model;
- two different chain models answer independently; the advisory is labelled only when both
  pass the checks and pick the same class. The first model's span is kept.

Package names and dates are never asked for: they come from OSV fields. The advisory text goes
to the model only inside `keystone.llm.prompt.data_block` and is never stored: rows keep the
class, the models, the prompt version, the span offsets and the text's SHA-256.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Literal

CLASSES = (
    "account_takeover",
    "maintainer_handover",
    "protestware",
    "malicious_release",
    "typosquat_or_new_package",
    "ordinary_vulnerability",
    "unclear",
)
# Incidents with a legitimate repository behind them: the backtest v2 classes. Typosquats and
# new packages have no legitimate repository; ordinary vulnerabilities are not incidents of the
# kind the fragility score is about.
REPO_LEVEL = ("account_takeover", "maintainer_handover", "protestware", "malicious_release")
LABELS = tuple(c for c in CLASSES if c != "unclear")

PROMPT_VERSION = "incident_label.v1"
MIN_SPAN = 15  # shorter quotes ("malicious") are too weak to support a class
MAX_SPAN = 400
MAX_TEXT = 4000  # characters of summary + details sent; offsets refer to this prefix

SYSTEM = """You classify one open-source security advisory into exactly one class.

Classes:
- account_takeover: an attacker gained control of a legitimate maintainer's or publisher's
  account or token (phishing, a stolen or leaked token, an expired email domain) and published
  unauthorized versions of an existing package.
- maintainer_handover: control of an existing package or repository was handed over (ownership
  or publish rights transferred) and malicious code was added after the handover.
- protestware: the package's own maintainer deliberately shipped code that sabotages, harms or
  disrupts users, or changes behaviour to make a statement.
- malicious_release: malicious code shipped in a release of an existing legitimate project
  through its own build or release process (a compromised CI workflow or build pipeline, or a
  malicious dependency added upstream) and the text does not say an account was taken over.
- typosquat_or_new_package: the package was malicious from its first version (a typosquat, a
  confusable name, or a new package created to attack); no legitimate project is behind it.
- ordinary_vulnerability: an unintentional security flaw in legitimate code (injection, denial
  of service, prototype pollution, memory safety and the like).
- unclear: the text does not say enough to choose one class.

Rules:
- Decide only from the advisory text. Do not use outside knowledge of the package.
- evidence: copy one short passage (one sentence or less) from the text, character for
  character, that supports the class. For unclear, copy the passage that comes closest.
- Describe packages and incidents only; never name, describe or judge a person.
- Answer with JSON only: {"incident_class": "<class>", "evidence": "<passage>"}."""


def answer_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["incident_class", "evidence"],
        "properties": {
            "incident_class": {"type": "string", "enum": list(CLASSES)},
            "evidence": {"type": "string"},
        },
    }


def advisory_text(record: dict[str, Any]) -> str:
    """Summary and details of an OSV record, cut to MAX_TEXT characters."""
    parts = [record.get(k) for k in ("summary", "details")]
    text = "\n\n".join(p.strip() for p in parts if isinstance(p, str) and p.strip())
    return text[:MAX_TEXT]


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def find_span(text: str, evidence: str) -> tuple[int, int] | None:
    """Offsets of `evidence` in `text`: exact, or with runs of whitespace allowed to differ.
    None when it does not occur or is outside the allowed length."""
    quote = evidence.strip()
    if not quote:
        return None
    at = text.find(quote)
    if at >= 0:
        span = (at, at + len(quote))
    else:
        match = re.search(r"\s+".join(re.escape(w) for w in quote.split()), text)
        if match is None:
            return None
        span = (match.start(), match.end())
    return span if MIN_SPAN <= span[1] - span[0] <= MAX_SPAN else None


Reason = Literal[
    "agreed",
    "unclear",
    "unparseable",
    "span_not_found",
    "disagreement",
    "passed",  # one vote passed its checks; `agreed` is only for a decision
]


@dataclass(frozen=True)
class Vote:
    """One model's checked answer. `label` is None when it may not count."""

    model: str
    raw_class: str | None  # the class as answered (listed values only), for agreement stats
    label: str | None
    span: tuple[int, int] | None
    reason: Reason


def check(answer: str, text: str, model: str) -> Vote:
    """Code's verdict on one answer (see the module docstring)."""
    try:
        start, end = answer.find("{"), answer.rfind("}")
        parsed = json.loads(answer[start : end + 1])
        cls = parsed["incident_class"]
        evidence = parsed["evidence"]
    except (ValueError, KeyError, TypeError):
        return Vote(model, None, None, None, "unparseable")
    if cls not in CLASSES or not isinstance(evidence, str):
        return Vote(model, None, None, None, "unparseable")
    if cls == "unclear":
        return Vote(model, cls, None, None, "unclear")
    span = find_span(text, evidence)
    if span is None:
        return Vote(model, cls, None, None, "span_not_found")
    return Vote(model, cls, cls, span, "passed")


@dataclass(frozen=True)
class Decision:
    label: str | None
    reason: Reason
    first: Vote
    second: Vote

    @property
    def span(self) -> tuple[int, int] | None:
        return self.first.span if self.label else None


def decide(first: Vote, second: Vote) -> Decision:
    """Labelled only when both votes passed their checks and agree."""
    for v in (first, second):
        if v.label is None:
            return Decision(None, v.reason, first, second)
    if first.label != second.label:
        return Decision(None, "disagreement", first, second)
    return Decision(first.label, "agreed", first, second)
