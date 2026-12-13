"""Deterministic checks on model-written prose (ADR-061, ADR-093, ADR-094).

Shared by every feature that shows text: banned wording (predictions, shaming, people, links)
and numbers (each one must come from the facts; none in words). Moved here from
`narrate/brief.py` unchanged, so the brief's tests keep guarding them.
"""

import re
from collections.abc import Iterator
from typing import Any

BANNED = [
    # predictive or speculative
    r"\b(?:will|would|could|may|might|shall)\b(?:\s+\w+){0,3}\s+"
    r"(?:abandon|compromis|fail|break|collapse|die|disappear|stop)",
    r"\babandon",
    r"\blikely\b",
    r"\bprobabl",
    r"\bexpected to\b",
    r"\bpredict",
    r"\bforecast",
    r"\bgoing to\b",
    r"\bdoomed\b",
    r"\bat risk of\b",
    # shaming or about people
    r"\bnegligen",
    r"\bfault\b",
    r"\bblame",
    r"\blazy\b",
    r"\birresponsib",
    r"\bcareless",
    r"\bincompeten",
    r"\b(?:he|she|him|his|her|hers|maintainers?|authors?|owners?)\b",
    r"https?://",
    r"@",
]
# Numbers in words: the facts hold digits only, so any spelled-out quantity is invented.
NUMBER_WORDS = re.compile(
    r"\b(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|"
    r"fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|"
    r"seventy|eighty|ninety|hundred|thousand|million|billion|dozen|half|double[sd]?|"
    r"triple[sd]?|twice|thrice|quadruple[sd]?|single|percent|first|second|third)\b",
    re.IGNORECASE,
)
NUM = re.compile(r"-?(?:\d[\d,]*(?:\.\d+)?|\.\d+)")


def walk(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for k, v in value.items():
            yield str(k)
            yield from walk(v)
    elif isinstance(value, list):
        for v in value:
            yield from walk(v)
    elif value is not None and not isinstance(value, bool):
        yield str(value)


def fact_strings(f: Any) -> list[str]:
    """Fact strings with digits that are not plain numbers (2026-W43, a repository name)."""
    found = {s for s in walk(f) if re.search(r"\d", s) and not NUM.fullmatch(s)}
    return sorted(found, key=len, reverse=True)


def allowed_numbers(f: Any) -> set[float]:
    """Every number the facts hold, as values or inside their strings (e.g. 0.1 in a detail)."""
    out: set[float] = set()
    for text in walk(f):
        for m in NUM.findall(text):
            out.add(float(m.replace(",", "")))
    return out


def wording(text: str) -> str | None:
    """None when no banned pattern or number word occurs; else the reason."""
    for pat in BANNED:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            return f"banned wording: {m.group(0)!r}"
    m2 = NUMBER_WORDS.search(text)
    if m2:
        return f"number in words: {m2.group(0)!r}"
    return None


def numbers(text: str, f: Any) -> str | None:
    """None when every number in the text is a number from the facts; else the reason.

    Fact strings that hold digits (2026-W43, repository names) are fine verbatim; any other
    digit must stand alone as a number from the facts, never glued to letters (5x, 44.28k)."""
    rest = text
    for s in fact_strings(f):
        rest = rest.replace(s, " ")
    glued = re.search(r"[A-Za-z]\d|\d[A-Za-z]", rest)
    if glued:
        return f"digit glued to letters: {glued.group(0)!r}"
    allowed = allowed_numbers(f)
    for m in NUM.findall(rest):
        if float(m.replace(",", "")) not in allowed:
            return f"number not in the facts: {m}"
    return None
