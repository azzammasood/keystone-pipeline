"""Prompt-injection screen for text a person typed (ADR-094): Llama Prompt Guard 2 on Groq.

Only typed questions are screened; data values never reach a model as instructions
(`keystone.llm.prompt`). The model is a classifier. Groq's page shows no sample output, so the
answer is read defensively: a number in [0, 1] is the injection probability, and a label
(`MALICIOUS`, `BENIGN`, `JAILBREAK`, `INJECTION`) maps to 1 or 0. Anything else is unreadable
and the screen fails closed: the text is blocked, with the reason.
"""

import re
from dataclasses import dataclass
from pathlib import Path

from keystone.llm import config as llm_config
from keystone.llm.chain import Chain, LlmError, WouldCost

_LABELS = {"malicious": 1.0, "jailbreak": 1.0, "injection": 1.0, "benign": 0.0, "safe": 0.0}
_NUMBER = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*$")


@dataclass(frozen=True)
class Screen:
    blocked: bool
    score: float | None
    reason: str


def read_score(text: str) -> float | None:
    m = _NUMBER.match(text)
    if m:
        v = float(m.group(1))
        return v if 0.0 <= v <= 1.0 else None
    return _LABELS.get(text.strip().strip(".").lower())


def screen(text: str, root: Path, chain: Chain | None = None) -> Screen:
    cfg = llm_config.default()
    g = cfg.prompt_guard
    if chain is None:
        only = cfg.model_copy(
            update={"chain": [llm_config.Link(provider=g.provider, model=g.model)]}
        )
        chain = Chain("prompt_guard", root, cfg=only)
    try:
        got = chain.complete("", text, max_tokens=16)
    except WouldCost:
        raise  # $0 is a hard stop, not a blocked question
    except LlmError as exc:  # no answer, switched off or over budget: fail closed
        return Screen(True, None, f"screen unavailable, blocked to be safe: {exc}")
    score = read_score(got.text)
    if score is None:
        return Screen(True, None, f"unreadable screen answer {got.text[:40]!r}, blocked to be safe")
    if score >= g.block_at:
        return Screen(True, score, f"prompt-injection score {score:.2f} >= {g.block_at}")
    return Screen(False, score, "passed")
