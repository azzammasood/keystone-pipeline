"""The free provider chain (ADR-094): Groq first, OpenRouter `:free` as the fallback.

One `complete()` call walks `config/llm.yml`'s chain in order until a model answers:
- HTTP 429: retried once on the same model when Retry-After is at most
  `retry_after_max_seconds`, otherwise the next model.
- Timeouts, connection errors and 5xx: the next model. Other 4xx: the next model.
- A provider whose key is not set is skipped without a request (`no_key`).
- HTTP 402, a non-zero listed price or a non-zero reported cost: `WouldCost`, a hard stop for
  the whole call ($0 only, CLAUDE.md). OpenRouter prices are checked before the first request
  to each model.
- Before every request the feature's kill switch, its tokens today (all models, from the
  ledger) and its requests this run are checked; a feature over budget raises `OverBudget`.

Every attempt is recorded in the ledger and as OTel gauges with GenAI attribute names. When
no model answers, `Exhausted` carries the attempts so the caller can say why.
"""

import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from keystone.llm import config as llm_config
from keystone.llm.ledger import Attempt, Ledger, Outcome, sha256_of
from keystone.telemetry.runlog import record_gauges


class LlmError(RuntimeError):
    pass


class WouldCost(LlmError):
    """A model, a price or a response is not free: a hard stop (CLAUDE.md, $0 only)."""


class Disabled(LlmError):
    """The feature's kill switch is off in config/llm.yml."""


class OverBudget(LlmError):
    """The feature's tokens today or requests this run are used up."""


class Exhausted(LlmError):
    """No model in the chain answered."""

    def __init__(self, attempts: list[Attempt]) -> None:
        self.attempts = attempts
        seen = ", ".join(f"{a.model}: {a.outcome}" for a in attempts) or "no model tried"
        super().__init__(f"no model answered ({seen})")

    @property
    def configured(self) -> bool:
        """False when every provider was skipped for a missing key."""
        return any(a.outcome != "no_key" for a in self.attempts)

    @property
    def rate_limited_only(self) -> bool:
        tried = [a for a in self.attempts if a.outcome != "no_key"]
        return bool(tried) and all(a.outcome == "rate_limited" for a in tried)


@dataclass(frozen=True)
class Completion:
    text: str
    provider: str
    model: str
    attempts: list[Attempt]

    @property
    def tokens(self) -> int:
        return sum(a.tokens for a in self.attempts)


_THINK = re.compile(r"<think>.*?(?:</think>|$)", re.DOTALL | re.IGNORECASE)


def strip_reasoning(text: str) -> str:
    """Drop a reasoning block some models put before the answer (`<think>...</think>`), even
    an unclosed one, so only the answer reaches the checks."""
    return _THINK.sub("", text).strip()


def _limits(host: str) -> float:
    from keystone.policy import load_policy

    return 1.0 / load_policy().limits_for(host).requests_per_second


@dataclass
class Chain:
    feature: str
    root: Path
    cfg: llm_config.LlmConfig = field(default_factory=llm_config.default)
    env: Mapping[str, str] = field(default_factory=lambda: os.environ)
    http: httpx.Client | None = None
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    interval: Callable[[str], float] = _limits  # seconds between requests to one host
    requests: int = 0
    _next: dict[str, float] = field(default_factory=dict)
    _free_checked: set[str] = field(default_factory=set)
    _listing_failed: set[str] = field(default_factory=set)  # providers: not asked again this run

    def __post_init__(self) -> None:
        self.ledger = Ledger(self.root)
        self._http = self.http or httpx.Client(timeout=self.cfg.timeout_seconds)

    @property
    def fingerprint(self) -> str:
        """The chain's models in order: part of every cache key."""
        return ">".join(link.model for link in self.cfg.chain)

    def configured(self) -> bool:
        return any(
            self.env.get(self.cfg.providers[link.provider].key_env) for link in self.cfg.chain
        )

    def _retry_after_max(self) -> float:
        own = self.cfg.feature(self.feature).retry_after_max_seconds
        return self.cfg.retry_after_max_seconds if own is None else own

    def _gate(self) -> None:
        f = self.cfg.feature(self.feature)
        if not f.enabled:
            raise Disabled(f"feature {self.feature!r} is switched off in config/llm.yml")
        if self.requests >= f.requests_per_run:
            raise OverBudget(f"{self.feature}: {f.requests_per_run} requests this run reached")
        used = self.ledger.tokens_today(self.feature, self.clock())
        if used >= f.tokens_per_day:
            raise OverBudget(f"{self.feature}: {used} of {f.tokens_per_day} tokens used today")

    def _pace(self, host: str) -> None:
        wait = self._next.get(host, 0.0) - time.monotonic()
        if wait > 0:
            self.sleep(wait)
        self._next[host] = time.monotonic() + self.interval(host)

    def _check_free(self, provider: str, model: str, headers: dict[str, str]) -> Outcome | None:
        """None when the model may be asked; else why it is skipped. A listed non-zero price
        raises WouldCost; a model that is not listed (withdrawn) or a failed listing only
        skips it, since nothing would be charged."""
        p = self.cfg.providers[provider]
        if not p.free_only or model in self._free_checked:
            return None
        if provider in self._listing_failed:
            return "transport"
        self._pace(p.host)  # the listing is a request to the same host
        try:
            got = self._http.get(f"{p.base_url}/models", headers=headers)
            got.raise_for_status()
            listed = {m["id"]: m for m in got.json().get("data", [])}
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            self._listing_failed.add(provider)
            return "transport"
        if model not in listed:
            return "unlisted"
        prices = listed[model].get("pricing") or {}
        if any(float(v or 0) != 0 for v in prices.values()):
            raise WouldCost(f"{model} has a non-zero price: {prices}")
        self._free_checked.add(model)
        return None

    def _record(
        self,
        provider: str,
        model: str,
        outcome: Outcome,
        status: int | None,
        usage: dict[str, Any],
        started: float,
        sha: str,
    ) -> Attempt:
        a = Attempt(
            at=self.clock().isoformat(),
            feature=self.feature,
            provider=provider,
            model=model,
            outcome=outcome,
            status=status,
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            latency_ms=int((time.monotonic() - started) * 1000),
            input_sha256=sha,
        )
        self.ledger.record(a)
        record_gauges(
            {
                "keystone_llm_input_tokens": a.prompt_tokens,
                "keystone_llm_output_tokens": a.completion_tokens,
                "keystone_llm_latency_ms": a.latency_ms,
            },
            {
                "gen_ai.operation.name": "chat",
                "gen_ai.provider.name": provider,
                "gen_ai.request.model": model,
                "keystone.feature": self.feature,
                "keystone.outcome": outcome,
            },
        )
        return a

    def complete(
        self,
        system: str,
        user: str,
        *,
        json_schema: dict[str, Any] | None = None,
        max_tokens: int = 4000,
    ) -> Completion:
        """The first answer along the chain. Raises Disabled, OverBudget, WouldCost, Exhausted."""
        sha = sha256_of(self.feature, system, user, json_schema)
        attempts: list[Attempt] = []
        for link in self.cfg.chain:
            p = self.cfg.providers[link.provider]
            key = self.env.get(p.key_env, "")
            if not key:
                attempts.append(
                    self._record(
                        link.provider, link.model, "no_key", None, {}, time.monotonic(), sha
                    )
                )
                continue
            headers = {"Authorization": f"Bearer {key}", "X-Title": "keystone-pipeline"}
            skip = self._check_free(link.provider, link.model, headers)
            if skip is not None:
                attempts.append(
                    self._record(link.provider, link.model, skip, None, {}, time.monotonic(), sha)
                )
                continue
            body: dict[str, Any] = {
                **link.extra,  # reasoning options only (config.py); the keys below win
                "model": link.model,
                "temperature": 0,
                "max_tokens": max_tokens,
                # no system message for a classifier (the prompt guard): only the text
                "messages": ([{"role": "system", "content": system}] if system else [])
                + [{"role": "user", "content": user}],
            }
            if p.free_only:
                body["usage"] = {"include": True}  # OpenRouter reports the cost; must be 0
            if json_schema is not None:
                body["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": "answer", "strict": True, "schema": json_schema},
                }
            for retry in (False, True):
                self._gate()
                self._pace(p.host)
                self.requests += 1
                started = time.monotonic()
                try:
                    resp = self._http.post(
                        f"{p.base_url}/chat/completions", headers=headers, json=body
                    )
                except httpx.HTTPError:
                    attempts.append(
                        self._record(link.provider, link.model, "transport", None, {}, started, sha)
                    )
                    break
                status = resp.status_code
                if status == 402:
                    self._record(link.provider, link.model, "would_cost", status, {}, started, sha)
                    raise WouldCost(f"{link.provider} answered 402 (payment required)")
                if status == 429:
                    attempts.append(
                        self._record(
                            link.provider, link.model, "rate_limited", status, {}, started, sha
                        )
                    )
                    after = resp.headers.get("retry-after", "")
                    try:
                        wait = max(0.0, float(after))
                    except ValueError:
                        wait = float("inf")
                    if not retry and wait <= self._retry_after_max():
                        self.sleep(wait)
                        continue
                    break
                if status >= 500:
                    attempts.append(
                        self._record(
                            link.provider, link.model, "transport", status, {}, started, sha
                        )
                    )
                    break
                if status >= 400:
                    attempts.append(
                        self._record(
                            link.provider, link.model, "http_error", status, {}, started, sha
                        )
                    )
                    break
                try:
                    data: dict[str, Any] = resp.json()
                    usage = data.get("usage") or {}
                    if not isinstance(usage, dict):
                        usage = {}
                except (ValueError, AttributeError):
                    attempts.append(
                        self._record(link.provider, link.model, "empty", status, {}, started, sha)
                    )
                    break
                cost = usage.get("cost")
                if cost is not None and float(cost) != 0:
                    self._record(
                        link.provider, link.model, "would_cost", status, usage, started, sha
                    )
                    raise WouldCost(f"{link.model} reported cost {cost}")
                try:
                    text = strip_reasoning(str(data["choices"][0]["message"].get("content") or ""))
                except (KeyError, IndexError, TypeError, AttributeError):
                    text = ""
                if not text:
                    attempts.append(
                        self._record(
                            link.provider, link.model, "empty", status, usage, started, sha
                        )
                    )
                    break
                attempts.append(
                    self._record(link.provider, link.model, "ok", status, usage, started, sha)
                )
                return Completion(text, link.provider, link.model, attempts)
        raise Exhausted(attempts)
