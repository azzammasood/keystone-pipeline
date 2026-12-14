"""`config/oncall_causes.yml` as typed causes with compiled signatures (ADR-099)."""

import re
from functools import cache
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from keystone.paths import CONFIG_DIR

CAUSES_YML = CONFIG_DIR / "oncall_causes.yml"
UNKNOWN = "unknown"
_ADR = re.compile(r"^ADR-\d{3}$")


class Cause(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    adr: str
    description: str
    signatures: list[str]
    runbook: str

    @field_validator("id")
    @classmethod
    def _slug(cls, v: str) -> str:
        if not re.fullmatch(r"[a-z][a-z0-9_]*", v) or v == UNKNOWN:
            raise ValueError(f"cause id {v!r} must be a snake_case slug other than 'unknown'")
        return v

    @model_validator(mode="after")
    def _cites(self) -> "Cause":
        if not _ADR.match(self.adr):
            raise ValueError(f"{self.id}: adr must look like ADR-123, got {self.adr!r}")
        if self.adr not in self.runbook:
            raise ValueError(f"{self.id}: the runbook line must cite {self.adr}")
        for s in self.signatures:
            try:
                re.compile(s)
            except re.error as exc:
                raise ValueError(f"{self.id}: bad signature {s!r}: {exc}") from exc
        return self

    @property
    def patterns(self) -> list[re.Pattern[str]]:
        return [re.compile(s) for s in self.signatures]  # re keeps its own compile cache


class Catalog(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    causes: list[Cause]

    @model_validator(mode="after")
    def _unique(self) -> "Catalog":
        ids = [c.id for c in self.causes]
        dup = sorted({i for i in ids if ids.count(i) > 1})
        if dup:
            raise ValueError(f"duplicate cause ids: {dup}")
        return self

    @property
    def ids(self) -> list[str]:
        return [c.id for c in self.causes]

    def get(self, cause_id: str) -> Cause | None:
        return next((c for c in self.causes if c.id == cause_id), None)


def load(path: Path = CAUSES_YML) -> Catalog:
    return Catalog.model_validate(yaml.safe_load(path.read_text("utf-8")))


@cache
def default() -> Catalog:
    return load()
