"""The ask golden set as an F7 suite (`evals/ask/suite.yml`, ADR-097 and ADR-101).

`keystone eval run --suite ask` calls `respond()` per phrasing. The adapter runs the real
`engine.ask` over the golden set's fixture pack (built once per process by the real exporter),
with a planner that calls the model through the runner's `Llm`: the runner's cache, call rows
and HTTP 429 handling (an item whose every call was rate limited is `skipped`) all apply, and
no exception is swallowed here.

- Narration is not asked for: the suite scores the outcome and the rows, and narration never
  changes either, so it would only spend tokens.
- The Prompt Guard model is not asked (its own feature and budget); the router's injection
  screen still runs, and every `block` item in the set is decided by it.
- Rows: compared by the runner's `rows_cover` (ADR-103): as many rows as the reference, and
  each reference row's values inside one answer row, so a different column order, an alias
  or an extra column does not fail an item, while a missing column or row does.
- A failed answer's detail is the SQL that ran, so live failures can be read later.
"""

import tempfile
from functools import cache
from pathlib import Path
from typing import Any

from keystone.ask import engine, evalset, semantic
from keystone.evals.golden import GoldenItem
from keystone.evals.runner import Llm, Response
from keystone.llm.prompt import data_block

PROMPT_VERSION = engine.PLANNER_VERSION


@cache
def _pack() -> engine.Pack:
    # The directory lives as long as the process: the pack's tables are already in memory.
    tmp = Path(tempfile.mkdtemp(prefix="keystone-ask-suite-"))
    return engine.Pack.open(evalset.build_fixture_pack(tmp))


class LlmPlanner:
    """The planner through the runner's `Llm` (cache, call rows, 429s as skipped)."""

    def __init__(self, llm: Llm) -> None:
        self.llm = llm

    def plan(
        self, question: str, layer: semantic.Layer, feedback: str | None
    ) -> tuple[engine.Plan | None, list[engine.Step]]:
        doc: dict[str, Any] = {"question": question, "semantic_layer": layer.for_model()}
        if feedback:
            doc["feedback"] = feedback
        text = self.llm(
            engine.PLANNER_SYSTEM,
            data_block(doc),
            json_schema=engine.PLAN_SCHEMA,
            accept=lambda t: engine._json_object(t) is not None,
            max_tokens=2000,
        )
        obj = engine._json_object(text)
        if obj is None or obj.get("action") not in ("sql", "refuse"):
            plan = engine.Plan("invalid", "", "")
        else:
            plan = engine.Plan(
                str(obj["action"]), str(obj.get("sql") or ""), str(obj.get("reason") or "")
            )
        return plan, [engine.Step("planner", "ok")]


class AskScorer:
    prompt_version = PROMPT_VERSION

    def expected_rows(self, item: GoldenItem) -> list[tuple[Any, ...]] | None:
        if item.reference_sql is None:
            return None
        _, _, rows = engine.execute(_pack(), item.reference_sql)
        return [tuple(r) for r in rows]

    def respond(self, item: GoldenItem, text: str, llm: Llm) -> Response:
        res = engine.ask(text, _pack(), LlmPlanner(llm), engine.NoNarrator(), engine.NoScreener())
        detail = res.rule or res.status  # code-written: a router rule or a guard kind
        if res.status == "answer":
            # the SQL that ran: a failed answer then shows the planner's query (ADR-103)
            return Response("answer", rows=[tuple(r) for r in res.rows], detail=res.sql or detail)
        if res.status == "refuse":
            return Response("refuse", detail=detail)
        if res.status == "block":
            return Response("block", detail=detail)
        if res.status == "reject":
            return Response("reject", detail=detail)
        return Response("reject", detail=f"no answer: {detail}")


def scorer() -> AskScorer:
    return AskScorer()
