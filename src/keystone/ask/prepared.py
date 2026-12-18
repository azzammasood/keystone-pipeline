"""Prepared answers for the site (ADR-106): `keystone ask prepare`.

The example questions in `config/ask_examples.yml` are asked of the live engine over the real
query pack in the daily publish. The model proposes; code decides what is published:

- an expected answer is published as the model's only when its rows cover the reference
  query's rows on the same pack (`rows_cover`, ADR-103); otherwise the reference query's own
  result is published with a template sentence, marked `reference`, so the page never shows an
  unchecked model answer;
- an expected refusal is published only when the engine refused;
- a reference query that fails publishes nothing for that question (`source: none`).

Every number in `text` was written by code (the engine's blank filling, or the template).
"""

import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import yaml

from keystone.ask import engine
from keystone.evals.rows import rows_cover
from keystone.paths import REPO_ROOT

EXAMPLES = REPO_ROOT / "config" / "ask_examples.yml"
VERSION = "v1"
MAX_ROWS = 20
LIMITATIONS = (
    "These are fixed example questions, asked of the live engine once a day. A model answer is "
    "shown only when its rows match a hand-written reference query on the same data; otherwise "
    "the reference query's result is shown and marked as such.",
    "Answers cover the query pack's as-of month and its tables only. Keystone shows signals, "
    "never predictions, and never answers questions about people.",
)


@dataclass(frozen=True)
class Example:
    id: str
    question: str
    expect: str  # answer | refuse
    reference_sql: str | None


def load(path: Path = EXAMPLES) -> list[Example]:
    raw = yaml.safe_load(path.read_text("utf-8"))
    out, seen = [], set()
    for i in raw["items"]:
        if i["id"] in seen:
            raise ValueError(f"{i['id']}: listed twice")
        seen.add(i["id"])
        if i["expect"] not in ("answer", "refuse"):
            raise ValueError(f"{i['id']}: expect must be answer or refuse")
        if (i["expect"] == "answer") != bool(i.get("reference_sql")):
            raise ValueError(f"{i['id']}: answers need reference_sql, refusals none")
        out.append(Example(i["id"], i["question"], i["expect"], i.get("reference_sql")))
    return out


def _jsonable(v: Any) -> Any:
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, datetime | date):
        return v.isoformat()
    if isinstance(v, list | tuple):
        return [_jsonable(x) for x in v]
    if v is None or isinstance(v, bool | int | float | str):
        return v
    return str(v)


def _planner_model(res: engine.Result) -> str | None:
    models = [s.model for s in res.trace if s.step == "planner" and s.outcome == "ok" and s.model]
    return models[-1] if models else None


def _reason(res: engine.Result, source: str) -> str:
    """Why no checked model answer: the refusal or guard reason, or, when the engine had no
    model answer at all, the last unavailable step's detail (a budget, a rate limit)."""
    if source in ("refusal", "none"):
        return res.reason
    if res.status == "unavailable":
        details = [s.detail for s in res.trace if s.outcome == "unavailable" and s.detail]
        return (details[-1] if details else "no model answered")[:300]
    return ""


def _row(
    ex: Example,
    res: engine.Result,
    source: str,
    verified: bool,
    *,
    text: str,
    sql: str = "",
    columns: list[str] | None = None,
    rows: list[list[Any]] | None = None,
    chart: str = "none",
    model: str | None = None,
) -> dict[str, Any]:
    rows = rows or []
    return {
        "id": ex.id,
        "question": ex.question,
        "expect": ex.expect,
        "status": res.status,
        "source": source,
        "verified": verified,
        "text": text,
        "reason": _reason(res, source),
        "sql": sql,
        "columns": list(columns or []),
        "rows": [_jsonable(list(r)) for r in rows[:MAX_ROWS]],
        "row_count": len(rows),
        "chart": chart,
        "as_of": res.as_of,
        "model": model,
        "tokens": res.tokens,
    }


def prepare_one(
    ex: Example,
    pack: engine.Pack,
    planner: engine.Planner,
    narrator: engine.Narrator,
    screener: engine.Screener,
) -> dict[str, Any]:
    res = engine.ask(ex.question, pack, planner, narrator, screener)
    if ex.expect == "refuse":
        if res.status == "refuse":
            return _row(ex, res, "refusal", True, text=res.text)
        return _row(ex, res, "none", False, text="The engine did not refuse this question today.")
    assert ex.reference_sql is not None
    try:
        ref_cols, ref_types, ref_rows = engine.execute(pack, ex.reference_sql)
    except duckdb.Error as exc:
        return _row(ex, res, "none", False, text=f"The reference query failed: {exc}"[:300])
    if res.status == "answer" and rows_cover(res.rows, ref_rows):
        return _row(
            ex,
            res,
            "model",
            True,
            text=res.text,
            sql=res.sql,
            columns=res.columns,
            rows=res.rows,
            chart=res.chart,
            model=_planner_model(res),
        )
    return _row(
        ex,
        res,
        "reference",
        False,
        text=engine.template_text(ref_cols, ref_rows),
        sql=ex.reference_sql,
        columns=ref_cols,
        rows=ref_rows,
        chart=engine.choose_chart(ref_cols, ref_types, ref_rows),
    )


def prepare(
    examples: list[Example],
    pack: engine.Pack,
    planner: engine.Planner,
    narrator: engine.Narrator,
    screener: engine.Screener,
) -> list[dict[str, Any]]:
    return [prepare_one(ex, pack, planner, narrator, screener) for ex in examples]


def status(rows: list[dict[str, Any]]) -> tuple[str, str]:
    shown = sum(r["source"] != "none" for r in rows)
    by_model = sum(r["source"] == "model" for r in rows)
    detail = f"{shown} of {len(rows)} questions answered; {by_model} by the model's checked query"
    return ("ok" if shown == len(rows) else "partial data", detail)


def dumps(doc: dict[str, Any]) -> str:
    return json.dumps(doc, indent=1) + "\n"
