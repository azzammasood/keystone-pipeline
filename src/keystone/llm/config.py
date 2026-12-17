"""`config/llm.yml` as typed settings (ADR-094)."""

from functools import cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, model_validator

from keystone.paths import CONFIG_DIR

LLM_YML = CONFIG_DIR / "llm.yml"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Provider(_Strict):
    base_url: str
    key_env: str
    host: str
    free_only: bool = False


# Request options a chain link may add: how reasoning is returned, nothing else. Model, usage
# (the cost report the $0 check reads), messages and limits are always set by the chain.
EXTRA_KEYS = frozenset({"reasoning_format", "reasoning", "reasoning_effort", "include_reasoning"})


class Link(_Strict):
    provider: str
    model: str
    extra: dict[str, Any] = {}  # request options for this model only (EXTRA_KEYS)

    @model_validator(mode="after")
    def _reasoning_only(self) -> "Link":
        bad = sorted(set(self.extra) - EXTRA_KEYS)
        if bad:
            raise ValueError(f"{self.model}: extra may only set {sorted(EXTRA_KEYS)}, not {bad}")
        return self


class Guard(_Strict):
    provider: str
    model: str
    block_at: float


class Feature(_Strict):
    enabled: bool
    tokens_per_day: int
    requests_per_run: int
    # A batch feature can wait longer on a 429 than an interactive one (ADR-105); None uses
    # the chain-wide `retry_after_max_seconds`.
    retry_after_max_seconds: float | None = None


class LlmConfig(_Strict):
    providers: dict[str, Provider]
    chain: list[Link]
    retry_after_max_seconds: float
    timeout_seconds: float
    prompt_guard: Guard
    features: dict[str, Feature]

    @model_validator(mode="after")
    def _known_providers(self) -> "LlmConfig":
        links: list[Link | Guard] = [*self.chain, self.prompt_guard]
        for link in links:
            if link.provider not in self.providers:
                raise ValueError(f"unknown provider {link.provider!r} for {link.model}")
            if self.providers[link.provider].free_only and not link.model.endswith(":free"):
                raise ValueError(f"{link.model} is not a :free model ($0 only)")
        return self

    def feature(self, name: str) -> Feature:
        if name not in self.features:
            raise KeyError(f"feature {name!r} is not in config/llm.yml")
        return self.features[name]


def load(path: Path = LLM_YML) -> LlmConfig:
    return LlmConfig.model_validate(yaml.safe_load(path.read_text("utf-8")))


@cache
def default() -> LlmConfig:
    return load()
