"""The call ledger and the output cache (ADR-094).

- Every attempt (one HTTP request to one model) is one JSON line in
  `<root>/llm/calls/<UTC date>.jsonl`: feature, provider, model, outcome, tokens, latency and
  the input's SHA-256. Never the prompt or the answer: the ledger is evidence, not a transcript.
- Budgets read the ledger: a feature's tokens on the current UTC day, all models together.
- The cache holds accepted outputs only, under (feature, model, prompt version, input hash).
"""

import hashlib
import json
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

Outcome = Literal[
    "ok",  # an answer came back
    "rate_limited",  # HTTP 429
    "transport",  # timeout, connection, 5xx
    "http_error",  # another 4xx
    "empty",  # 200 with no content
    "no_key",  # the provider's key is not set: skipped without a request
    "unlisted",  # a `:free` model no longer listed by the provider: skipped
    "would_cost",  # 402 or a non-zero price or cost: a hard stop
]


@dataclass(frozen=True)
class Attempt:
    at: str  # ISO 8601, UTC
    feature: str
    provider: str
    model: str
    outcome: Outcome
    status: int | None
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int
    input_sha256: str

    @property
    def tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


def sha256_of(*parts: Any) -> str:
    blob = json.dumps(parts, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


class Ledger:
    def __init__(self, root: Path) -> None:
        self.dir = root / "llm"

    def _calls(self, day: date) -> Path:
        return self.dir / "calls" / f"{day.isoformat()}.jsonl"

    def record(self, a: Attempt) -> None:
        path = self._calls(datetime.fromisoformat(a.at).astimezone(UTC).date())
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(asdict(a), sort_keys=True) + "\n")

    def attempts(self, day: date | None = None) -> Iterator[Attempt]:
        files = [self._calls(day)] if day else sorted((self.dir / "calls").glob("*.jsonl"))
        for path in files:
            if not path.exists():
                continue
            for line in path.read_text("utf-8").splitlines():
                if line.strip():
                    yield Attempt(**json.loads(line))

    def tokens_today(self, feature: str, now: datetime) -> int:
        day = now.astimezone(UTC).date()
        return sum(a.tokens for a in self.attempts(day) if a.feature == feature)

    def _cached(self, feature: str, key: str) -> Path:
        return self.dir / "cache" / feature / f"{key}.json"

    def cache_get(self, feature: str, key: str) -> dict[str, Any] | None:
        path = self._cached(feature, key)
        if not path.exists():
            return None
        got: dict[str, Any] = json.loads(path.read_text("utf-8"))
        return got

    def cache_put(self, feature: str, key: str, value: dict[str, Any]) -> None:
        path = self._cached(feature, key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(value, indent=1, sort_keys=True) + "\n", "utf-8")
        tmp.replace(path)


def summary(ledger: Ledger) -> list[dict[str, Any]]:
    """`ai[]` evidence for pipeline_metrics.json: per feature, what ran, on which models."""
    by: dict[str, dict[str, Any]] = {}
    for a in ledger.attempts():
        f = by.setdefault(
            a.feature,
            {"feature": a.feature, "attempts": 0, "answers": 0, "tokens": 0, "models": set()},
        )
        f["attempts"] += 1
        f["tokens"] += a.tokens
        if a.outcome == "ok":
            f["answers"] += 1
            f["models"].add(a.model)
            f["last_answer"] = max(f.get("last_answer", ""), a.at)
    out = []
    for f in sorted(by.values(), key=lambda x: x["feature"]):
        if not f["answers"]:
            continue  # a feature that never got an answer is not evidence (tool credibility)
        out.append({**f, "models": sorted(f["models"])})
    return out
