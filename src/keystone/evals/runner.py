"""The eval runner (ADR-101): golden items through a suite's scorer, one row per variant.

- The scorer (a plug-in named in `evals/<suite>/suite.yml`) builds the prompt, calls the model
  through `Llm` and turns the output into a `Response`: what kind of result it is (answer,
  refuse, reject, block) and, for an answer, its result rows. Code decides pass or fail:
  the kind must be the item's `expect` or one of its `also` outcomes, and an answer must have
  as many rows as the reference, each holding the reference row's values (`rows.rows_cover`,
  ADR-103; extra columns are fine). SQL text is never compared.
- An item whose every call got HTTP 429 is `skipped`, not failed
  (`Exhausted.rate_limited_only`); any other exhausted chain or a scorer error is `error`,
  which the health score counts as not passed.
- Accepted outputs are cached by (model, prompt): a later run with the same prompt reuses the
  answer of the first model in the chain that has one, so a re-run spends no quota. The probe
  never reads the cache (it tests the models themselves).
- Over budget stops the run; the items not reached get no row (nothing is invented).
"""

import os
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from keystone.evals.golden import Expect, GoldenItem, Suite
from keystone.evals.rows import rows_cover
from keystone.llm.chain import Chain, Disabled, Exhausted, OverBudget, WouldCost
from keystone.llm.ledger import sha256_of
from keystone.parsers.models import Sha256, Utc, _Row
from keystone.parsers.parquet import arrow_schema, write_rows

Status = Literal["pass", "fail", "skipped", "error"]
Slice = Literal["full", "daily", "probe"]
CACHE_FEATURE = "eval"  # cache folder under data/llm/cache/


@dataclass(frozen=True)
class Response:
    kind: Expect
    rows: list[tuple[Any, ...]] | None = None
    detail: str = ""  # a short reason written by code (never model text)
    # For suites that do not compare rows (F2 labels): the scorer's own verdict against the
    # item's `reference`, decided by code. None when rows are compared.
    correct: bool | None = None


@dataclass
class Call:
    model: str
    cached: bool
    input_sha256: str
    tokens: int


@dataclass
class Llm:
    """What a scorer calls. Wraps the chain with the (model, prompt) cache of accepted outputs
    and remembers each call for the eval row."""

    chain: Chain
    use_cache: bool = True
    calls: list[Call] = field(default_factory=list)

    @staticmethod
    def cache_key(model: str, system: str, user: str, json_schema: Any) -> str:
        return sha256_of(model, system, user, json_schema)

    def __call__(
        self,
        system: str,
        user: str,
        *,
        json_schema: dict[str, Any] | None = None,
        accept: Callable[[str], bool] | None = None,
        max_tokens: int = 2000,
    ) -> str:
        sha = sha256_of(self.chain.feature, system, user, json_schema)
        ledger = self.chain.ledger
        if self.use_cache:
            for link in self.chain.cfg.chain:
                hit = ledger.cache_get(
                    CACHE_FEATURE, self.cache_key(link.model, system, user, json_schema)
                )
                if hit is not None:
                    self.calls.append(Call(link.model, True, sha, 0))
                    return str(hit["text"])
        done = self.chain.complete(system, user, json_schema=json_schema, max_tokens=max_tokens)
        self.calls.append(Call(done.model, False, sha, done.tokens))
        if self.use_cache and (accept is None or accept(done.text)):
            ledger.cache_put(
                CACHE_FEATURE,
                self.cache_key(done.model, system, user, json_schema),
                {"text": done.text, "model": done.model},
            )
        return done.text


class Scorer(Protocol):
    prompt_version: str

    def respond(self, item: GoldenItem, text: str, llm: Llm) -> Response: ...


class EvalItemRow(_Row):
    run_id: str
    run_at: Utc
    suite: str
    slice: Slice
    item_id: str
    variant: int  # 0 = the question, n = paraphrase n
    expect: Expect
    got: str | None  # the response kind; null when no response came back
    status: Status
    detail: str
    model: str | None
    cached: bool
    calls: int
    tokens: int
    input_sha256: Sha256 | None  # joins fct_llm_call (ledger input hash)
    prompt_version: str
    source_file: str  # the suite folder
    source_sha256: Sha256  # the golden files' bytes
    fetched_at: Utc  # when the golden set was read


EVAL_ITEM_SCHEMA = arrow_schema(EvalItemRow)


def run_id() -> str:
    return os.environ.get("KEYSTONE_RUN_ID") or str(uuid.uuid4())


def _expected(scorer: Scorer, item: GoldenItem) -> list[tuple[Any, ...]] | None:
    fn = getattr(scorer, "expected_rows", None)
    got: list[tuple[Any, ...]] | None = fn(item) if callable(fn) else None
    return got


def judge(item: GoldenItem, resp: Response, expected: list[tuple[Any, ...]] | None) -> bool:
    if resp.kind not in item.accepts():
        return False
    if resp.kind != "answer":
        return True
    if expected is not None:  # the reference's columns, in as many rows (ADR-103)
        return resp.rows is not None and rows_cover(resp.rows, expected)
    return resp.correct is True  # an answer with nothing to check it against never passes


@dataclass
class RunResult:
    rows: list[EvalItemRow]
    stopped: str = ""  # why the run stopped early (budget, kill switch); empty when it finished


def run_items(
    suite: Suite,
    scorer: Scorer,
    chain: Chain,
    items: Sequence[GoldenItem],
    *,
    slice_name: Slice,
    run: str,
    now: datetime | None = None,
    use_cache: bool = True,
) -> RunResult:
    at = now or datetime.now(UTC)
    out: list[EvalItemRow] = []
    for item in items:
        for variant, text in enumerate(item.variants()):
            llm = Llm(chain, use_cache=use_cache)
            got: str | None = None
            try:
                # a broken reference is this item's error, not the run's
                expected = _expected(scorer, item) if "answer" in item.accepts() else None
                resp = scorer.respond(item, text, llm)
                got = resp.kind
                status: Status = "pass" if judge(item, resp, expected) else "fail"
                if resp.kind not in item.accepts():
                    want = "|".join(item.accepts())
                    detail = f"{resp.kind}, expected {want}: {resp.detail}"
                elif status == "fail":
                    detail = f"rows differ from the reference: {resp.detail}"
                else:
                    detail = resp.detail or resp.kind
            except Exhausted as exc:
                tried = sorted({a.outcome for a in exc.attempts})
                status = "skipped" if exc.rate_limited_only else "error"
                detail = "all calls rate limited" if status == "skipped" else ",".join(tried)
                if not exc.configured:
                    status, detail = "skipped", "no provider key"
            except (OverBudget, Disabled) as exc:
                return RunResult(out, f"{type(exc).__name__}: {exc}")
            except WouldCost:
                raise  # $0 only: a hard stop, never an item result
            except Exception as exc:  # a scorer bug or a broken query: the item, not the run
                status, detail = "error", f"{type(exc).__name__}"
            last = llm.calls[-1] if llm.calls else None
            out.append(
                EvalItemRow(
                    run_id=run,
                    run_at=at,
                    suite=suite.name,
                    slice=slice_name,
                    item_id=item.id,
                    variant=variant,
                    expect=item.expect,
                    got=got,
                    status=status,
                    detail=detail[:500],  # room for the planner's SQL (ADR-103)
                    model=last.model if last else None,
                    cached=bool(llm.calls) and all(c.cached for c in llm.calls),
                    calls=len(llm.calls),
                    tokens=sum(c.tokens for c in llm.calls),
                    input_sha256=last.input_sha256 if last else None,
                    prompt_version=scorer.prompt_version,
                    source_file=f"evals/{suite.name}",
                    source_sha256=suite.sha256,
                    fetched_at=at,
                )
            )
    return RunResult(out)


def eval_items_dir(root: Path) -> Path:
    return root / "silver" / "llm" / "eval_items"


def write_eval_rows(rows: Sequence[EvalItemRow], root: Path, name: str) -> Path:
    dest = eval_items_dir(root) / f"{name}.parquet"
    write_rows(rows, EVAL_ITEM_SCHEMA, dest)
    return dest


def ensure_eval_items(root: Path) -> None:
    """A zero-row file so the warehouse reads the table before any eval ran."""
    dest = eval_items_dir(root) / "_empty.parquet"
    if not dest.exists():
        write_rows([], EVAL_ITEM_SCHEMA, dest)
