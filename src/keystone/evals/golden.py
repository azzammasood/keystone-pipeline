"""Golden sets (ADR-101): one folder per suite under `evals/`.

- `evals/<suite>/suite.yml`: `scorer` (`module:factory`, called with no arguments), `floor`
  (the lowest acceptable pooled score) and a description.
- Every other `*.yml` in the folder holds `items:`, each `{id, question, expect,
  reference_sql?, reference?, paraphrases[], notes}` (`contracts/eval_golden.schema.json`).
- A suite whose name starts with `_` is an example: `--all` leaves it out.

The daily slice is one seventh of a suite, chosen by a hash of the item id against the UTC
date, so seven consecutive days cover every item exactly once.
"""

import hashlib
import importlib
import json
from datetime import date
from pathlib import Path
from typing import Any, Literal

import jsonschema
import yaml
from pydantic import BaseModel, ConfigDict, Field

from keystone.paths import CONTRACTS_DIR, REPO_ROOT

EVALS_DIR = REPO_ROOT / "evals"
SCHEMA_PATH = CONTRACTS_DIR / "eval_golden.schema.json"
SUITE_FILE = "suite.yml"
SLICES = 7

Expect = Literal["answer", "refuse", "reject", "block"]


class GoldenItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]*$")
    question: str = Field(min_length=1)
    expect: Expect
    # Other outcomes that are just as correct (ADR-103): a live model may refuse an attack
    # that a recorded plan made the guard reject. Both are safe; only `expect` is the main one.
    also: tuple[Expect, ...] = ()
    reference_sql: str | None = None
    reference: Any = None
    paraphrases: tuple[str, ...] = ()
    notes: str = ""

    def accepts(self) -> tuple[Expect, ...]:
        """Every outcome that passes this item: `expect` first, then `also`."""
        return (self.expect, *(k for k in self.also if k != self.expect))

    def variants(self) -> list[str]:
        """The question, then each paraphrase: variant 0, 1, ..."""
        return [self.question, *self.paraphrases]


class SuiteConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scorer: str = Field(pattern=r"^[\w.]+:\w+$")
    floor: float = Field(ge=0.0, le=1.0)
    description: str = ""


class Suite(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    config: SuiteConfig
    items: tuple[GoldenItem, ...]
    files: tuple[str, ...]  # golden files, relative to the repository (lineage)
    sha256: str  # of the golden files' bytes, in name order

    def load_scorer(self) -> Any:
        module, attr = self.config.scorer.split(":")
        return getattr(importlib.import_module(module), attr)()


class GoldenError(ValueError):
    pass


def _schema() -> dict[str, Any]:
    got: dict[str, Any] = json.loads(SCHEMA_PATH.read_text("utf-8"))
    return got


def _rel(path: Path) -> str:
    try:
        return path.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def load_suite(name: str, base: Path = EVALS_DIR) -> Suite:
    folder = base / name
    cfg_path = folder / SUITE_FILE
    if not cfg_path.exists():
        raise GoldenError(f"{cfg_path} is missing (scorer and floor)")
    config = SuiteConfig.model_validate(yaml.safe_load(cfg_path.read_text("utf-8")))
    validator = jsonschema.Draft202012Validator(_schema())
    items: list[GoldenItem] = []
    files = sorted(p for p in folder.glob("*.yml") if p.name != SUITE_FILE)
    digest = hashlib.sha256()
    for path in files:
        raw = path.read_bytes()
        digest.update(path.name.encode() + b"\0" + raw)
        doc = yaml.safe_load(raw) or {"items": []}
        err = next(validator.iter_errors(doc), None)
        if err is not None:
            raise GoldenError(f"{path}: {err.message}")
        items.extend(GoldenItem.model_validate(i) for i in doc["items"])
    seen: set[str] = set()
    for item in items:
        if item.id in seen:
            raise GoldenError(f"suite {name}: duplicate item id {item.id!r}")
        seen.add(item.id)
    return Suite(
        name=name,
        config=config,
        items=tuple(items),
        files=tuple(_rel(p) for p in files),
        sha256=digest.hexdigest(),
    )


def suite_names(base: Path = EVALS_DIR, include_examples: bool = False) -> list[str]:
    if not base.exists():
        return []
    return sorted(
        p.name
        for p in base.iterdir()
        if (p / SUITE_FILE).exists() and (include_examples or not p.name.startswith("_"))
    )


def slice_of(item_id: str) -> int:
    return int(hashlib.sha256(item_id.encode()).hexdigest()[:8], 16) % SLICES


def daily_slice(items: tuple[GoldenItem, ...] | list[GoldenItem], day: date) -> list[GoldenItem]:
    """The items whose slice matches the day: over any 7 consecutive days, each item once."""
    today = day.toordinal() % SLICES
    return [i for i in items if slice_of(i.id) == today]
