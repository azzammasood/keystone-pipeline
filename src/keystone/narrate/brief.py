"""The weekly risk brief (Phase 10, ADR-061): prose by the shared free model chain (Groq, then
OpenRouter `:free`; ADR-094) over facts read from the site exports, never numbers of its own.

- Facts: the radar's status and top rows, backtest outcomes and a missed freshness target,
  all read from the exported JSON (`keystone export site`).
- Cache: the answer is stored under the SHA-256 of the facts, the model and the prompt
  version, so the same input never asks twice.
- Checks: every number in the text must appear in the facts, the text must avoid predictive
  or shaming wording and must not name people (no `@`, no URLs). A failing text is not
  published (`rejected`, with the reason).
- $0 and limits: `keystone.llm.chain` (free models only, budgets and the kill switch in
  `config/llm.yml`); at most `MAX_REQUESTS` answers are asked per run. Without any provider
  key the brief is `skipped` and says so.
- The facts reach the model as a quoted data block (`keystone.llm.prompt`): repository names
  are third-party text and can never instruct the model.
"""

import hashlib
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from keystone.export import envelope
from keystone.llm import prose
from keystone.llm.chain import Chain, WouldCost
from keystone.llm.prompt import data_block

PROMPT_VERSION = "brief-6"  # brief-6: no engine profile, freshness only when missed
MAX_REQUESTS = 2
MAX_CHARS = 1500
TOP = 5
SOURCES = [
    {"name": "Keystone site exports", "url": "https://github.com/azzammasood/keystone-pipeline"}
]

SYSTEM = (
    "You write a short weekly brief for an open-source supply-chain risk radar. Use only the "
    "facts given as JSON. Write 3 to 6 plain sentences, no lists, no headings. Copy every "
    "number exactly as it appears in the facts, as digits; do not compute, round or add "
    "numbers, and never write a quantity in words. Give a repository's numbers only in a "
    "sentence that names that repository. The "
    "score components are 'signals' (say so once); describe data status in plain words. "
    "Never predict what will happen, never say a project will be abandoned or "
    "compromised, never use 'likely', never blame, name or mention people or maintainers. "
    "If the data is partial, pending or late, say so plainly; otherwise do not mention data "
    "status, freshness or how the radar was run."
)


def iso_week(now: datetime) -> str:
    y, w, _ = now.isocalendar()
    return f"{y}-W{w:02d}"


def facts(site: Path, now: datetime) -> dict[str, Any]:
    radar = json.loads((site / "radar.json").read_text("utf-8"))
    bt = json.loads((site / "backtests.json").read_text("utf-8"))
    pm = json.loads((site / "pipeline_metrics.json").read_text("utf-8"))
    status = radar.get("status") or {"state": "ok", "detail": ""}
    out: dict[str, Any] = {
        "week": iso_week(now),
        "radar": {
            "state": status["state"],
            "detail": status["detail"],
            "repositories": radar["row_count"],
            "top": [
                {
                    "repository": r["repo_name"] or f"repository id {r['repo_id']}",
                    "risk": r["risk"],
                    "fragility": r["fragility"],
                    "strongest_signals": [s["name"] for s in r["top_signals"]],
                }
                for r in radar["rows"][:TOP]
            ],
        },
        "backtest": [{"incident": r["id"], "outcome": r["outcome"]} for r in bt["rows"]],
    }
    # A met target and the engine profile are not news; readers find both on Pipeline Live.
    if pm["freshness"]["status"] != "ok":
        out["data_freshness_target"] = {"breach": "missed"}.get(
            pm["freshness"]["status"], "unknown"
        )
    return out


def input_sha256(f: dict[str, Any], model: str) -> str:
    blob = json.dumps({"facts": f, "model": model, "prompt": PROMPT_VERSION}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


_strings = prose.fact_strings
allowed_numbers = prose.allowed_numbers


def check(text: str, f: dict[str, Any]) -> str | None:
    """None when the text passes; else the first reason it fails."""
    if not text.strip():
        return "empty text"
    if len(text) > MAX_CHARS:
        return f"longer than {MAX_CHARS} characters"
    reason = prose.wording(text) or prose.numbers(text, f)
    if reason:
        return reason
    return misattributed(text, f)


# A sentence ends at . ! or ? followed by space (a decimal point is followed by a digit).
_SENTENCE = re.compile(r"(?<=[.!?])\s+")


def misattributed(text: str, f: dict[str, Any]) -> str | None:
    """A number that belongs to one top repository (its risk, fragility) must sit in a
    sentence that names that repository (ADR-093): membership in the facts alone would let the
    text give one repository's score to another. Numbers that are also global facts pass."""
    top = (f.get("radar") or {}).get("top") or []
    own: dict[str, set[float]] = {}
    for r in top:
        name = str(r.get("repository") or "")
        if name:
            own[name] = allowed_numbers({k: v for k, v in r.items() if k != "repository"})
    if not own:
        return None
    radar = {k: v for k, v in (f.get("radar") or {}).items() if k != "top"}
    shared = allowed_numbers({**{k: v for k, v in f.items() if k != "radar"}, "radar": radar})
    specific = set().union(*own.values()) - shared
    strings = _strings(f)
    for sentence in _SENTENCE.split(text):
        named = [n for n in own if n in sentence]
        ok = shared.union(*(own[n] for n in named)) if named else shared
        rest = sentence
        for s in strings:
            rest = rest.replace(s, " ")
        for m in prose.NUM.findall(rest):
            v = float(m.replace(",", ""))
            if v in specific and v not in ok:
                where = ", ".join(named) if named else "no repository"
                return f"number not attributed: {m} in a sentence naming {where}"
    return None


Ask = Callable[[str, str], str]  # (system, user) -> text


def chain_ask(chain: Chain) -> tuple[Ask, Callable[[], str | None]]:
    """The shared free chain (ADR-094) as an Ask, and which model gave the last answer."""
    last: list[str] = []

    def ask(system: str, user: str) -> str:
        got = chain.complete(system, user)
        last.append(got.model)
        return got.text

    return ask, lambda: last[-1] if last else None


def write_brief(
    site: Path,
    cache_dir: Path,
    *,
    root: Path,
    model: str,
    ask: Ask | None,
    skip_reason: str = "",
    now: datetime | None = None,
    answered_by: Callable[[], str | None] | None = None,
) -> dict[str, Any]:
    """Write `site/brief.json` (one row) and return the row."""
    now = now or datetime.now(UTC)
    f = facts(site, now)
    sha = input_sha256(f, model)
    cached = cache_dir / f"{sha}.json"
    row: dict[str, Any]
    hit = json.loads(cached.read_text("utf-8")) if cached.exists() else None
    if hit is not None and hit.get("text") and check(hit["text"], f) is not None:
        hit = None  # the checks tightened since it was cached: never republish unchecked
    if hit is not None:
        row = {**hit, "outcome": "cached"}
    elif ask is None:
        row = _row(f, None, None, sha, "skipped", skip_reason or "no language model configured")
    else:
        user = data_block(f, "facts")
        reason = "no answer"
        text = ""
        error = ""
        for _ in range(MAX_REQUESTS):
            try:
                text = ask(SYSTEM, user)
            except WouldCost:
                raise  # $0 is a hard stop, never a skipped brief
            except Exception as exc:  # quota, cost guard, network: the exports still publish
                error = f"model error: {type(exc).__name__}: {str(exc)[:200]}"
                break
            found = check(text, f)
            if found is None:
                break
            reason = found
            user += f"\n\nYour last text was refused ({found}). Write it again."
        if error:
            # the model that answered last, or none: never the chain's fingerprint
            row = _row(f, None, answered_by() if answered_by else model, sha, "error", error)
        elif check(text, f) is None:
            who = (answered_by() if answered_by else None) or model
            row = _row(f, text, who, sha, "written", "every number checked against the facts")
            cached.parent.mkdir(parents=True, exist_ok=True)
            cached.write_bytes((json.dumps(row, indent=2) + "\n").encode())
        else:
            row = _row(
                f, None, (answered_by() if answered_by else None) or model, sha, "rejected", reason
            )
    state = {"written": "ok", "cached": "ok"}.get(row["outcome"], "skipped")
    doc = envelope.wrap(
        "brief",
        "v1",
        [row],
        produced=envelope.recorded_profile(root),
        sources=SOURCES,
        status=(state, row["detail"]),
        now=now,
    )
    (site / "brief.json").write_bytes((json.dumps(doc, indent=2) + "\n").encode())
    return row


def _row(
    f: dict[str, Any], text: str | None, model: str | None, sha: str, outcome: str, detail: str
) -> dict[str, Any]:
    return {
        "week": f["week"],
        "text": text,
        "model": model,
        "input_sha256": sha,
        "outcome": outcome,
        "detail": detail,
    }
