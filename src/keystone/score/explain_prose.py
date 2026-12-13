"""Sentences for an explanation (F4, ADR-098): a deterministic template, and optionally the free
model chain (`keystone.llm.chain`, feature `explain`) for the drivers' wording.

The model never writes a number. It gets the drivers as a quoted data block
(`keystone.llm.prompt`) and answers JSON: the order of the drivers and, per driver, one
sentence with blanks (`{share}`, `{sub}`). Code checks the order is exactly the given drivers,
that no sentence holds a digit or an unknown blank, fills the blanks, and checks the whole text
with `keystone.llm.prose` (banned wording, numbers only from the facts). The headline, the
counterfactuals and the movement are always the template's, since they carry the solved
numbers. On any failure the whole text is the template's, with the reason.

Framing is helpful ("what would change this signal"), never failure or blame.
"""

import hashlib
import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from keystone.llm import prose
from keystone.llm.chain import Chain, WouldCost
from keystone.llm.prompt import data_block

PROMPT_VERSION = "explain-1"
TOP = 3  # drivers described per repository
MAX_SENTENCE = 240

LABELS: dict[str, tuple[str, str]] = {
    # name: (label, what would lower this signal; no digits, no number words)
    "concentration": (
        "Maintenance concentration",
        "More people sharing reviews, merges and releases lowers this signal.",
    ),
    "contributor_churn": (
        "Contributor turnover",
        "Earlier contributors taking on maintenance work again in the recent months lowers "
        "this signal.",
    ),
    "activity_trend": (
        "Activity trend",
        "Recent monthly activity back at its earlier level lowers this signal.",
    ),
    "responsiveness": (
        "Open issues and pull requests",
        "Closing or triaging more of the issues and pull requests opened in the window lowers "
        "this signal.",
    ),
    "release_recency": ("Release recency", "A new release lowers this signal."),
    "members_added": (
        "Collaborators added",
        "This signal clears once no collaborator has been added in the recent months of the "
        "window.",
    ),
    "vulnerabilities": (
        "Recorded advisories",
        "This signal reflects the advisories recorded for the mapped packages before the cut "
        "and not withdrawn by it.",
    ),
}

SYSTEM = (
    "You help maintainers of open-source projects read a risk radar's signals. For each driver "
    "in the data, write ONE plain sentence that says what the signal measures and what kind of "
    "change in the project would lower it. Write NO digits and no numbers in words; where a "
    "number belongs, write the blank {share} (the driver's share of the fragility, a percent) "
    "or {sub} (its sub-score from 0 to 1), exactly so, with braces. Every sentence must contain "
    "{share}. Order the drivers from the most to the least useful to read first. Never predict, "
    "never say a project is failing, abandoned or at risk of anything, never use 'likely', "
    "never blame or mention people, maintainers, owners or authors. Answer only JSON: "
    '{"order": ["<driver>", ...], "sentences": {"<driver>": "<sentence>", ...}}.'
)

Ask = Callable[[str, str], str]  # (system, user) -> text


def _date(cut: str) -> str:
    return str(cut)[:10]


def _pct(share: float) -> float:
    return round(100 * share, 1)


def _floor2(x: float) -> float:
    return math.floor(x * 100 + 1e-9) / 100


def _label(name: str) -> tuple[str, str]:
    return LABELS.get(name, (name.replace("_", " ").capitalize(), ""))


def top_drivers(expl: dict[str, Any]) -> list[dict[str, Any]]:
    return [d for d in expl["drivers"] if d["available"] and (d["points"] or 0) > 0][:TOP]


def facts(expl: dict[str, Any], repo: str | None) -> dict[str, Any]:
    """Every number the text may show, as displayed (the prose checks read these). The
    repository's name is never among them: it is third-party text, and neither the template
    nor the model's sentences need it (`repo` only serves the refusal of a sentence naming
    it)."""
    m = expl.get("movement")
    out: dict[str, Any] = {
        "cut": _date(expl["cut"]),
        "fragility": expl["fragility"],
        "reference_size": expl["reference_size"],
        "reference": expl["reference"],
        "in_top_decile": expl["in_top_decile"],
        "outside_top_decile_at_most": expl["outside_top_decile_at_most"],
        "drivers": [],
    }
    for d in top_drivers(expl):
        cf = d.get("counterfactual") or {}
        row: dict[str, Any] = {
            "driver": d["name"],
            "label": _label(d["name"])[0],
            "share_pct": _pct(d["share"] or 0.0),
            "sub": round(float(d["sub"]), 2),
        }
        if expl["in_top_decile"] and cf.get("reachable") and cf.get("needed_sub") is not None:
            row["needed_sub_at_most"] = _floor2(float(cf["needed_sub"]))
        out["drivers"].append(row)
    if m:
        out["movement"] = {
            "previous_cut": _date(m["previous_cut"]),
            "previous_fragility": m["previous_fragility"],
            "fragility_change_abs": abs(m["fragility_change"]),
        }
    return out


def _headline(f: dict[str, Any]) -> str:
    head = f"At the cut of {f['cut']}, the fragility signal is {f['fragility']}"
    if f["outside_top_decile_at_most"] is None:
        return f"{head}; {f['reference_size']} {f['reference']} are too few to rank it."
    where = f"decile of the {f['reference_size']} {f['reference']}"
    if f["in_top_decile"]:
        return f"{head}, in the top {where} (above {f['outside_top_decile_at_most']})."
    return f"{head}, outside the top {where} ({f['outside_top_decile_at_most']} or lower)."


def _driver(d: dict[str, Any]) -> str:
    label, hint = _label(d["driver"])
    s = f"{label} gives {d['share_pct']}% of the fragility (sub-score {d['sub']})."
    return f"{s} {hint}" if hint else s


def _counterfactuals(f: dict[str, Any], expl: dict[str, Any]) -> list[str]:
    if not f["in_top_decile"] or f["outside_top_decile_at_most"] is None:
        return []
    out = []
    by_name = {d["name"]: d for d in expl["drivers"]}
    for d in f["drivers"]:
        label = _label(d["driver"])[0].lower()
        if "needed_sub_at_most" in d:
            out.append(
                f"With the other signals unchanged, a {label} sub-score of "
                f"{d['needed_sub_at_most']} or lower would move it out of the top decile."
            )
        elif (by_name[d["driver"]].get("counterfactual") or {}).get("reachable") is False:
            out.append(f"On its own, a change in {label} cannot move it out of the top decile.")
    return out


def _movement(f: dict[str, Any]) -> list[str]:
    m = f.get("movement")
    if not m:
        return []
    if m["fragility_change_abs"] == 0:
        how = "did not change"
    else:
        how = (
            "rose by" if f["fragility"] > m["previous_fragility"] else "fell by"
        ) + f" {m['fragility_change_abs']}"
    return [
        f"Since the previous cut of {m['previous_cut']} (fragility {m['previous_fragility']}), "
        f"the signal {how}."
    ]


def template(expl: dict[str, Any], repo: str | None = None) -> list[str]:
    f = facts(expl, repo)
    return [
        _headline(f),
        *(_driver(d) for d in f["drivers"]),
        *_counterfactuals(f, expl),
        *_movement(f),
    ]


def check(sentences: list[str], f: dict[str, Any]) -> str | None:
    """None when the text passes the shared prose checks against the displayed facts."""
    text = " ".join(sentences)
    return prose.wording(text) or prose.numbers(text, f)


_BLANK = re.compile(r"\{([a-z_]*)\}")
# Beyond llm/prose.py's list: verdicts on a project, advice to leave it, links and markup.
JUDGEMENT = re.compile(
    r"\b(?:dead|unmaintained|unsafe|insecure|avoid|switch|deprecat\w*|risky|danger\w*|"
    r"bad|poor|neglect\w*|broken|worst|warning|beware)\b|www\.|\b\w+\.(?:com|org|net|io|dev)\b|"
    r"[\[\]<>`*_#|]",
    re.IGNORECASE,
)


def _names(repo: str | None) -> list[str]:
    """The owner and name segments of `owner/name` (at least 2 characters)."""
    return [p for p in re.split(r"[/\s]+", repo or "") if len(p) >= 2]


def refuse(sentence: str, repo: str | None) -> str | None:
    """Why a model sentence is refused beyond the shared checks, or None."""
    m = JUDGEMENT.search(sentence)
    if m:
        return f"judgement, link or markup: {m.group(0)!r}"
    low = sentence.lower()
    for part in _names(repo):
        if re.search(rf"(?<![\w-]){re.escape(part.lower())}(?![\w-])", low):
            return f"names the repository or its owner: {part!r}"
    return None


def _parse(text: str) -> dict[str, Any]:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in the answer")
    got = json.loads(text[start : end + 1])
    if not isinstance(got, dict):
        raise ValueError("the answer is not a JSON object")
    return got


def from_model(answer: str, expl: dict[str, Any], repo: str | None) -> list[str]:
    """The text with the model's order and sentences, numbers filled by code; raises
    ValueError with the reason when the answer cannot be used."""
    f = facts(expl, repo)
    rows = {d["driver"]: d for d in f["drivers"]}
    got = _parse(answer)
    order, sentences = got.get("order"), got.get("sentences")
    if not isinstance(order, list) or sorted(map(str, order)) != sorted(rows):
        raise ValueError(f"order is not exactly the drivers: {order!r}")
    if not isinstance(sentences, dict) or set(sentences) != set(rows):
        raise ValueError("sentences do not match the drivers")
    body = []
    for name in order:
        raw = str(sentences[name]).strip()
        if not raw or len(raw) > MAX_SENTENCE:
            raise ValueError(f"{name}: empty or longer than {MAX_SENTENCE} characters")
        if re.search(r"\d", raw):
            raise ValueError(f"{name}: a digit in the sentence")
        blanks = set(_BLANK.findall(raw))
        if not blanks <= {"share", "sub"} or "share" not in blanks:
            raise ValueError(f"{name}: blanks {sorted(blanks)} (need share; only share, sub)")
        filled = raw.replace("{share}", f"{rows[name]['share_pct']}%").replace(
            "{sub}", str(rows[name]["sub"])
        )
        if "{" in filled or "}" in filled:
            raise ValueError(f"{name}: a brace left after filling")
        why = refuse(raw, repo)
        if why:
            raise ValueError(f"{name}: {why}")
        body.append(filled)
    reordered = {**f, "drivers": [rows[n] for n in order]}
    out = [_headline(f), *body, *_counterfactuals(reordered, expl), *_movement(f)]
    reason = check(out, f)
    if reason:
        raise ValueError(reason)
    return out


def input_sha256(f: dict[str, Any], fingerprint: str) -> str:
    blob = json.dumps(
        {"facts": f, "model": fingerprint, "prompt": PROMPT_VERSION, "system": SYSTEM},
        sort_keys=True,
    )
    return hashlib.sha256(blob.encode()).hexdigest()


def chain_ask(chain: Chain) -> tuple[Ask, Callable[[], str | None]]:
    last: list[str] = []

    def ask(system: str, user: str) -> str:
        got = chain.complete(system, user, max_tokens=1200)
        last.append(got.model)
        return got.text

    return ask, lambda: last[-1] if last else None


def text(
    expl: dict[str, Any],
    repo: str | None = None,
    *,
    ask: Ask | None = None,
    answered_by: Callable[[], str | None] | None = None,
    fingerprint: str = "",
    cache_dir: Path | None = None,
    skip_reason: str = "",
    cache_only: bool = False,
) -> dict[str, Any]:
    """The explanation's sentences: the model's wording when it passes every check, else the
    template's, saying why. WouldCost ($0) propagates; every other model error falls back.
    With `cache_only`, a cached answer is used but the model is not asked."""
    tmpl = template(expl, repo)
    reason = check(tmpl, facts(expl, repo))
    if reason:  # the template itself must pass: a failure here is a bug, never published
        raise ValueError(f"template text fails the prose checks: {reason}")
    out = {"sentences": tmpl, "source": "template", "model": None, "detail": ""}
    f = facts(expl, repo)
    if not f["drivers"]:
        return {**out, "detail": "no signal adds to the fragility"}
    if ask is None:
        return {**out, "detail": skip_reason or "no language model configured"}
    sha = input_sha256(f, fingerprint)
    cached = cache_dir / f"{sha}.json" if cache_dir else None
    if cached is not None and cached.exists():
        try:
            hit = json.loads(cached.read_text("utf-8"))
            sentences = from_model(hit["answer"], expl, repo)
            return {
                "source": "model",
                "model": hit["model"],
                "detail": hit["detail"],
                "sentences": sentences,
            }
        except (ValueError, KeyError, TypeError):
            pass  # unreadable, or the checks tightened since it was cached: ask again
    if cache_only:
        return {**out, "detail": skip_reason or "no cached wording"}
    try:
        answer = ask(SYSTEM, data_block(f, "facts"))
    except WouldCost:
        raise
    except Exception as exc:  # quota, network, kill switch: the template is published
        return {**out, "detail": f"model error: {type(exc).__name__}: {str(exc)[:160]}"}
    who = answered_by() if answered_by else None
    try:
        sentences = from_model(answer, expl, repo)
    except (ValueError, TypeError) as exc:
        return {**out, "model": who, "detail": f"model text refused: {str(exc)[:160]}"}
    row = {
        "source": "model",
        "model": who,
        "detail": "the model ordered the drivers and wrote the wording; code filled the numbers",
    }
    if cached is not None:
        cached.parent.mkdir(parents=True, exist_ok=True)
        tmp = cached.with_suffix(".tmp")
        tmp.write_bytes((json.dumps({**row, "answer": answer}, indent=2) + "\n").encode())
        tmp.replace(cached)  # atomic: a reader never sees half a file
    return {**row, "sentences": sentences}


MAX_MODEL = 20  # repositories per run whose wording is asked of the model


@dataclass
class Narrator:
    """Text for many explanations in one run: the model for at most `budget` repositories in
    the top decile (asked in the order given), the template for the rest."""

    ask: Ask | None = None
    answered_by: Callable[[], str | None] | None = None
    fingerprint: str = ""
    cache_dir: Path | None = None
    skip_reason: str = ""
    budget: int = MAX_MODEL
    asked: int = 0
    models: list[str] = field(default_factory=list)  # who wrote each model text this run

    def __call__(self, expl: dict[str, Any], repo: str | None = None) -> dict[str, Any]:
        ask = self.ask
        skip = self.skip_reason
        cache_only = False
        if ask is not None and not expl["in_top_decile"]:
            ask, skip = None, "template for repositories outside the top decile"
        elif ask is not None and self.asked >= self.budget:
            # no new request, but wording the model already wrote is still used
            cache_only, skip = True, f"model budget of {self.budget} repositories per run used"
        counted: list[bool] = []

        def counting(system: str, user: str) -> str:
            counted.append(True)
            assert self.ask is not None
            return self.ask(system, user)

        got = text(
            expl,
            repo,
            ask=counting if ask is not None else None,
            answered_by=self.answered_by,
            fingerprint=self.fingerprint,
            cache_dir=self.cache_dir,
            skip_reason=skip,
            cache_only=cache_only,
        )
        self.asked += len(counted)
        if got["source"] == "model" and got["model"]:
            self.models.append(str(got["model"]))
        return got
