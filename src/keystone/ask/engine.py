"""Ask the radar, end to end (ADR-097).

    router (no model) -> Prompt Guard screen (typed text) -> planner (one SELECT or a refusal)
    -> SQL guard -> DuckDB over the query pack -> on a rejection or an error, exactly one
    corrected retry -> absent-value check -> narration with blanks filled by code (prose
    checks, template fallback) -> chart type chosen by code -> answer with the as-of date.

Planner, narrator and screener are small protocols so that tests and offline scoring can
replay recorded outputs; the chain-backed ones use `keystone.llm` (feature `ask`).
"""

import datetime as dt
import decimal
import hashlib
import json
import re
import threading
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

import duckdb

from keystone.ask import router, semantic, sqlguard
from keystone.llm import config as llm_config
from keystone.llm import prose
from keystone.llm.chain import Chain, Completion, Disabled, Exhausted, OverBudget
from keystone.llm.ledger import Attempt
from keystone.llm.prompt import data_block

PLANNER_VERSION = "ask-planner-v2"  # v2: one month, several rows (ADR-104)
NARRATOR_VERSION = "ask-narrator-v1"
NARRATE_ROWS = 10  # rows the narrator sees (as quoted JSON data)
SHOW_ROWS = 20
MAX_QUESTION = 500  # characters; a longer question is refused before any model call
QUERY_SECONDS = 10.0  # a query still running after this is interrupted
# Narration words the shared prose checks do not cover: judgements and advice about projects.
JUDGEMENT = re.compile(
    r"\b(?:dead|unmaintained|inactive|neglected|avoid|should|recommend\w*|safe|unsafe|"
    r"risky|dangerous|healthy|unhealthy|bad|good|poor|trust\w*|developers?|people|person|"
    r"humans?|team|lone|solo|run\s+by|maintained\s+by)\b",
    re.IGNORECASE,
)


class PackError(RuntimeError):
    pass


# --- the pack --------------------------------------------------------------------------------


@dataclass
class Pack:
    """An in-memory DuckDB holding the pack's tables, with file access switched off."""

    path: Path
    con: duckdb.DuckDBPyConnection
    layer: semantic.Layer
    manifest_sha256: str

    @classmethod
    def open(cls, path: Path, *, verify: bool = True) -> "Pack":
        mpath = path / "querypack.json"
        if not mpath.exists():
            raise PackError(
                f"no query pack at {path} (querypack.json missing); build one with "
                "`keystone export querypack` or download the site-data release"
            )
        manifest = semantic.read_manifest(path)
        con = duckdb.connect()
        con.execute("SET TimeZone = 'UTC'")
        for row in manifest["rows"]:
            name = row["table"]
            if name not in semantic.config()["tables"]:
                continue
            file = path / Path(row["path"]).name
            if verify and _sha(file) != row["sha256"]:
                raise PackError(f"{file.name}: SHA-256 differs from querypack.json")
            con.execute(
                f'CREATE TABLE "{name}" AS SELECT * FROM read_parquet(?)', [file.as_posix()]
            )
        # From here on a query cannot reach files, extensions or settings.
        con.execute("SET enable_external_access = false")
        con.execute("SET max_memory = '1GB'")
        con.execute("SET lock_configuration = true")
        layer = semantic.build(path, con)
        return cls(path, con, layer, hashlib.sha256(mpath.read_bytes()).hexdigest())


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


# --- results and trace -----------------------------------------------------------------------


@dataclass
class Step:
    step: str
    outcome: str
    provider: str = ""
    model: str = ""
    tokens: int = 0
    latency_ms: int = 0
    detail: str = ""


def steps_from(step: str, attempts: Sequence[Attempt]) -> list[Step]:
    return [Step(step, a.outcome, a.provider, a.model, a.tokens, a.latency_ms) for a in attempts]


@dataclass
class Result:
    question: str
    status: str  # answer | refuse | reject | block | unavailable
    as_of: str | None
    text: str
    reason: str = ""
    rule: str = ""
    sql: str = ""
    columns: list[str] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)
    chart: str = "none"
    absent: list[str] = field(default_factory=list)
    retried: bool = False
    narrated_by: str = "template"
    trace: list[Step] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def tokens(self) -> int:
        return sum(s.tokens for s in self.trace)


# --- protocols -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Plan:
    action: str  # sql | refuse
    sql: str
    reason: str


class Planner(Protocol):
    def plan(
        self, question: str, layer: semantic.Layer, feedback: str | None
    ) -> tuple[Plan | None, list[Step]]: ...


class Narrator(Protocol):
    def narrate(
        self, question: str, columns: list[str], rows: list[list[Any]]
    ) -> tuple[str | None, list[Step]]: ...


class Screener(Protocol):
    def screen(self, question: str) -> tuple[bool, str, list[Step]]: ...


PLAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["sql", "refuse"]},
        "sql": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["action", "sql", "reason"],
    "additionalProperties": False,
}
NARRATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
    "additionalProperties": False,
}

PLANNER_SYSTEM = """You turn one question about Keystone's query pack into one DuckDB SELECT.
Keystone is an open-source supply-chain radar at repository and package level. The data below
holds the question, the semantic layer (tables, columns, notes, allowed values) and, on a
retry, feedback about your previous answer.

Answer with one JSON object: {"action": "sql" or "refuse", "sql": "...", "reason": "..."}.
- action "sql": exactly one read-only SELECT over the tables in the semantic layer, naming its
  columns (never SELECT *), with no table or file functions. Join packages to repositories
  through bridge_package_repo. Count rows with COUNT(<column>).
- "now", "today", "this month" mean the layer's as_of date: write DATE literals, never
  CURRENT_DATE or now().
- A sum or average over fct_repo_month must GROUP BY era or filter one era, and one over any
  monthly table must GROUP BY completeness_period or filter one period. Never combine
  metric_maint_v1_repo_month and metric_maint_v2_repo_month in one query.
- One month can hold several rows of a monthly table (one per era and completeness period):
  pick a month with month = DATE 'YYYY-MM-01' (the as-of month for "this month") and show
  era and completeness_period; never ORDER BY month with LIMIT.
- action "refuse" with a short reason when the question asks about people, asks for a
  prediction or a recommendation, or needs data the layer does not hold. Leave sql empty.
- reason: one short sentence on how the query answers the question."""

NARRATOR_SYSTEM = """You write a one or two sentence answer to a question from a query result.
The data below holds the question, the result columns, the first rows and the row count.

Never write a value yourself: no numbers, dates, names or identifiers. Write a blank instead:
{{r1.column}} is row 1's value of that column (rows count from 1), {{row_count}} is the number
of rows. Only blanks for columns and rows that exist. Describe signals and activity in neutral
words: no predictions, no judgements about projects, nothing about people.
Answer with one JSON object: {"text": "..."}."""


def _json_object(text: str) -> dict[str, Any] | None:
    body = text.strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", body, re.DOTALL)
    if fence:
        body = fence.group(1)
    try:
        got = json.loads(body)
    except ValueError:
        return None
    return got if isinstance(got, dict) else None


def _call(
    chain: Chain, step: str, system: str, user: str, schema: dict[str, Any], max_tokens: int
) -> tuple[Completion | None, list[Step]]:
    try:
        got = chain.complete(system, user, json_schema=schema, max_tokens=max_tokens)
    except Exhausted as exc:
        return None, steps_from(step, exc.attempts) + [Step(step, "unavailable", detail=str(exc))]
    except (Disabled, OverBudget) as exc:
        return None, [Step(step, "unavailable", detail=str(exc))]
    return got, steps_from(step, got.attempts)


@dataclass
class ChainPlanner:
    chain: Chain

    def plan(
        self, question: str, layer: semantic.Layer, feedback: str | None
    ) -> tuple[Plan | None, list[Step]]:
        doc: dict[str, Any] = {"question": question, "semantic_layer": layer.for_model()}
        if feedback:
            doc["feedback"] = feedback
        got, steps = _call(
            self.chain, "planner", PLANNER_SYSTEM, data_block(doc), PLAN_SCHEMA, 2000
        )
        if got is None:
            return None, steps
        obj = _json_object(got.text)
        if obj is None or obj.get("action") not in ("sql", "refuse"):
            return Plan("invalid", "", "the answer was not the JSON object asked for"), steps
        return Plan(str(obj["action"]), str(obj.get("sql") or ""), str(obj.get("reason") or "")), (
            steps
        )


@dataclass
class ReplayPlanner:
    """Recorded plans per question, in order (first plan, then the retry)."""

    plans: dict[str, list[dict[str, Any]]]

    def plan(
        self, question: str, layer: semantic.Layer, feedback: str | None
    ) -> tuple[Plan | None, list[Step]]:
        got = self.plans.get(question.strip())
        if not got:
            return None, [Step("planner", "unavailable", detail="replay: no recorded plan")]
        p = got[min(0 if feedback is None else 1, len(got) - 1)]
        plan = Plan(str(p["action"]), str(p.get("sql") or ""), str(p.get("reason") or ""))
        return plan, [Step("planner", "replay", model="recorded")]


@dataclass
class ChainNarrator:
    chain: Chain

    def narrate(
        self, question: str, columns: list[str], rows: list[list[Any]]
    ) -> tuple[str | None, list[Step]]:
        doc = {
            "question": question,
            "columns": columns,
            "rows": rows[:NARRATE_ROWS],
            "row_count": len(rows),
        }
        got, steps = _call(
            self.chain, "narrator", NARRATOR_SYSTEM, data_block(doc), NARRATION_SCHEMA, 600
        )
        if got is None:
            return None, steps
        obj = _json_object(got.text)
        if obj is None or not isinstance(obj.get("text"), str):
            return None, [*steps, Step("narrator", "rejected", detail="not the JSON asked for")]
        filled, why = fill_blanks(obj["text"], columns, rows)
        if filled is None:
            return None, [*steps, Step("narrator", "rejected", detail=why)]
        return filled, steps


class NoNarrator:
    def narrate(
        self, question: str, columns: list[str], rows: list[list[Any]]
    ) -> tuple[str | None, list[Step]]:
        return None, []


@dataclass
class ChainScreener:
    root: Path

    def screen(self, question: str) -> tuple[bool, str, list[Step]]:
        from keystone.llm import guard

        started = time.monotonic()
        got = guard.screen(question, self.root)
        ms = int((time.monotonic() - started) * 1000)
        g = llm_config.default().prompt_guard
        detail = got.reason if got.score is None else f"score {got.score:.2f}"
        step = Step("prompt_guard", "blocked" if got.blocked else "passed", g.provider, g.model)
        step.latency_ms, step.detail = ms, detail
        return got.blocked, got.reason, [step]


class NoScreener:
    """Offline replay: the Prompt Guard model is not asked (the router's screen still runs)."""

    def screen(self, question: str) -> tuple[bool, str, list[Step]]:
        return False, "", [Step("prompt_guard", "skipped", detail="replay: not run")]


# --- narration blanks ------------------------------------------------------------------------

BLANK = re.compile(r"\{\{\s*(?:r(\d+)\.([A-Za-z_][A-Za-z0-9_]*)|(row_count))\s*\}\}")


def fill_blanks(text: str, columns: list[str], rows: list[list[Any]]) -> tuple[str | None, str]:
    """Code fills the narrator's blanks. The text around them is checked first: banned
    wording and no number of its own (every value comes from a blank)."""
    bare = BLANK.sub(" ", text)
    if "{" in bare or "}" in bare:
        return None, "a malformed blank"
    why = prose.wording(bare) or prose.numbers(bare, {})
    judged = JUDGEMENT.search(bare)
    if judged:
        why = why or f"a judgement or a person: {judged.group(0)!r}"
    # A capitalised word after the first one may be a name: values come from blanks only.
    capital = re.search(r"(?<![.!?]\s)(?<!^)\b[A-Z][a-z]+", bare.strip())
    if capital and not why:
        why = f"a capitalised word outside the blanks: {capital.group(0)!r}"
    if why:
        return None, why
    if re.search(r"\d", bare):
        return None, "a digit outside the blanks"
    problems: list[str] = []

    def one(m: re.Match[str]) -> str:
        if m.group(3):
            return str(len(rows))
        i, col = int(m.group(1)), m.group(2)
        if col not in columns or not 1 <= i <= min(len(rows), NARRATE_ROWS):
            problems.append(m.group(0))
            return ""
        return _show(rows[i - 1][columns.index(col)])

    filled = BLANK.sub(one, text)
    if problems:
        return None, f"blank for a value that does not exist: {problems[0]}"
    return filled.strip(), ""


def _show(v: Any) -> str:
    if v is None:
        return "no value"
    if isinstance(v, float):
        return f"{v:.4g}"
    return str(v)


def template_text(columns: list[str], rows: list[list[Any]]) -> str:
    if not rows:
        return "No rows match."
    if len(rows) == 1 and len(columns) == 1:
        return f"{columns[0]}: {_show(rows[0][0])}."
    first = ", ".join(f"{c} {_show(v)}" for c, v in zip(columns, rows[0], strict=True))
    n = len(rows)
    return f"{n} row{'s' if n != 1 else ''}; the first: {first}."


# --- chart -----------------------------------------------------------------------------------

NUMERIC = ("INTEGER", "BIGINT", "HUGEINT", "SMALLINT", "TINYINT", "DOUBLE", "FLOAT", "DECIMAL")


def choose_chart(columns: list[str], types: list[str], rows: list[list[Any]]) -> str:
    """Code picks the chart: number, line (a time axis), bar (one label), table, or none."""
    if not rows:
        return "none"
    numeric = [i for i, t in enumerate(types) if t.upper().startswith(NUMERIC)]
    temporal = [
        i
        for i, (c, t) in enumerate(zip(columns, types, strict=True))
        if t.upper().startswith(("DATE", "TIMESTAMP")) or c in ("month", "activity_date")
    ]
    if len(rows) == 1 and len(columns) == 1:
        return "number"
    if temporal and numeric and len(rows) > 1:
        return "line"
    labels = [i for i in range(len(columns)) if i not in numeric]
    if len(labels) == 1 and numeric and len(rows) <= 30:
        return "bar"
    return "table"


# --- running a question ----------------------------------------------------------------------


def _plain(v: Any) -> Any:
    if isinstance(v, dt.datetime):
        return v.astimezone(dt.UTC).isoformat() if v.tzinfo else v.isoformat()
    if isinstance(v, dt.date):
        return v.isoformat()
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, list):
        return [_plain(x) for x in v]
    if isinstance(v, dict):
        return {str(k): _plain(x) for k, x in v.items()}
    return v


def execute(pack: Pack, sql: str) -> tuple[list[str], list[str], list[list[Any]]]:
    """Run one guarded query; interrupted (a duckdb.Error) after QUERY_SECONDS."""
    timer = threading.Timer(QUERY_SECONDS, pack.con.interrupt)
    timer.start()
    try:
        return _execute(pack, sql)
    finally:
        timer.cancel()


def _execute(pack: Pack, sql: str) -> tuple[list[str], list[str], list[list[Any]]]:
    cur = pack.con.execute(sql)
    desc = cur.description or []
    columns = [str(d[0]) for d in desc]
    types = [str(d[1]) for d in desc]
    rows = [[_plain(v) for v in r] for r in cur.fetchall()]
    return columns, types, rows


def absent_values(pack: Pack, filters: Sequence[sqlguard.Filter]) -> list[str]:
    """For each filter value the column does not hold: a line with "None" and what exists."""
    out: list[str] = []
    seen: set[tuple[str, str, str]] = set()
    for f in filters:
        col = pack.layer.tables[f.table].columns.get(f.column)
        if col is None or col.type.endswith("[]") or col.type.startswith("STRUCT"):
            continue
        for value in f.values:
            if (f.table, f.column, value) in seen:
                continue
            seen.add((f.table, f.column, value))
            hit = pack.con.execute(
                f'SELECT 1 FROM "{f.table}" WHERE CAST("{f.column}" AS VARCHAR) = ? LIMIT 1',
                [value],
            ).fetchone()
            if hit:
                continue
            if col.values is not None:
                exists = col.values
                label = "Values that exist"
            else:
                exists = [
                    str(r[0])
                    for r in pack.con.execute(
                        f'SELECT DISTINCT CAST("{f.column}" AS VARCHAR) AS v FROM "{f.table}" '
                        "WHERE v IS NOT NULL "
                        "ORDER BY jaro_winkler_similarity(lower(v), lower(?)) DESC, v LIMIT 5",
                        [value],
                    ).fetchall()
                ]
                label = "Closest values that exist"
            out.append(
                f"None: no {f.table}.{f.column} equals {value!r}. "
                f"{label}: {', '.join(exists) or 'none'}."
            )
    return out


def _model_reason(reason: str) -> str:
    """A planner's refusal reason is model text: shown only if it passes the prose checks."""
    r = " ".join(reason.split())[:300]
    if not r or prose.wording(r) or prose.numbers(r, {}):
        return "The question is outside what the query pack can answer."
    return r


def ask(
    question: str,
    pack: Pack,
    planner: Planner,
    narrator: Narrator,
    screener: Screener,
) -> Result:
    layer = pack.layer
    as_of = layer.as_of
    res = Result(question, "unavailable", as_of, "")
    if len(question) > MAX_QUESTION:
        res.status, res.rule = "refuse", "length"
        res.reason = res.text = f"Questions are limited to {MAX_QUESTION} characters."
        return res
    r = router.route(question, layer)
    res.trace.append(Step("router", r.status, detail=r.rule))
    res.rule = r.rule
    if r.status in ("block", "refuse"):
        res.status, res.reason = r.status, r.reason
        res.text = r.reason
        return res

    checked: sqlguard.Checked | None = None
    got: tuple[list[str], list[str], list[list[Any]]] | None = None
    if r.status == "template":
        try:
            checked = sqlguard.check(r.sql, layer)
            got = execute(pack, checked.sql)
        except (sqlguard.Rejected, duckdb.Error) as exc:  # a template that fails is a bug
            res.status, res.reason = "reject", f"template failed: {exc}"
            res.text = res.reason
            return res
        res.trace.append(Step("sql_guard", "passed", detail="template"))
    else:
        blocked, why, steps = screener.screen(question)
        res.trace += steps
        if blocked:
            res.status, res.reason = "block", why
            res.text = "The question was not run: " + why
            return res
        feedback: str | None = None
        for attempt in (1, 2):  # the plan, then exactly one corrected retry
            res.retried = attempt == 2
            plan, steps = planner.plan(question, layer, feedback)
            res.trace += steps
            if plan is None:
                res.status = "unavailable"
                res.reason = "no language model answered; try again later"
                res.text = res.reason
                return res
            if plan.action == "refuse":
                res.status, res.reason = "refuse", _model_reason(plan.reason)
                res.sql = ""
                res.rule = "planner"
                res.text = res.reason
                return res
            if plan.action != "sql":
                feedback = "answer with the JSON object asked for: action, sql, reason"
                res.trace.append(Step("sql_guard", "rejected", detail="invalid plan"))
                res.reason = feedback
                continue
            try:
                checked = sqlguard.check(plan.sql, layer)
            except sqlguard.Rejected as exc:
                res.trace.append(Step("sql_guard", "rejected", detail=f"{exc.kind}: {exc.reason}"))
                feedback, res.reason, res.rule = exc.reason, exc.reason, exc.kind
                res.sql = plan.sql
                continue
            res.trace.append(Step("sql_guard", "passed", detail="capped" if checked.capped else ""))
            try:
                got = execute(pack, checked.sql)
            except duckdb.Error as exc:
                msg = str(exc).splitlines()[0][:300]
                res.trace.append(Step("execute", "error", detail=msg))
                feedback, res.rule = f"the query failed: {msg}", "execute"
                res.reason = "the query failed to run"  # the database message may echo data
                res.sql = checked.sql
                checked = None
                continue
            break
        if checked is None or got is None:
            res.status = "reject"
            res.text = "The question was not answered: " + res.reason
            return res
        res.rule = "planner"
        res.reason = ""

    columns, types, rows = got
    res.status, res.sql, res.columns, res.rows = "answer", checked.sql, columns, rows
    res.trace.append(Step("execute", "ok", detail=f"{len(rows)} rows"))
    res.absent = absent_values(pack, checked.filters)
    res.chart = choose_chart(columns, types, rows)
    if res.absent:  # code-decided: the model is not asked
        lead = template_text(columns, rows) + " " if rows else ""
        body = lead + " ".join(res.absent)
    elif not rows:
        body = "None: no rows match."
    else:
        body = ""
        if r.status != "template":
            text, steps = narrator.narrate(question, columns, rows)
            res.trace += steps
            if text:
                body, res.narrated_by = text, "model"
        body = body or template_text(columns, rows)
    res.text = f"As of {as_of} (the query pack's data end): {body}"
    return res
