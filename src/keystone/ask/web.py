"""Ask the radar on the website (ADR-107): the context the site's Worker and browser share.

The Worker (keystone-site/worker) holds the model keys, the quotas and Turnstile; it runs the
router and asks the planner and the narrator. The browser runs the checked SQL in DuckDB-WASM
over the query pack and fills every number. Neither keeps its own copy of a prompt, a rule or a
pattern: `context()` publishes them from this package, so a change here reaches the site in the
next daily publish.

What the site ports is the logic only (guard over DuckDB's parse tree, router, prose checks,
blank filling). `parity()` writes the cases that pin the ports to this Python: every golden
question through the router, every golden and recorded query through the guard (with DuckDB's
serialized parse tree, so the site's tests need no database), and narration texts through
`fill_blanks`. The site's tests fail on any verdict that differs.
"""

import json
from pathlib import Path
from typing import Any

import duckdb
import yaml

from keystone.ask import engine, evalset, router, sqlguard
from keystone.evals.golden import load_suite
from keystone.llm import prose
from keystone.llm.prompt import PREAMBLE
from keystone.paths import REPO_ROOT

VERSION = "v1"
CONTEXT_VERSION = 1
PARITY = REPO_ROOT / "tests" / "fixtures" / "ask_parity.json"

# DuckDB's names (json_serialize_sql) for the functions sqlguard.ALLOWED_FUNCS allows by
# sqlglot class; operators (+, LIKE as ~~, ...) are FUNCTION nodes with is_operator set.
DUCKDB_FUNCTIONS = sorted(
    {
        "any_value", "arbitrary", "arg_max", "arg_min", "argmax", "argmin", "max_by", "min_by",
        "array_contains", "list_contains", "list_has", "array_has",
        "array_length", "len", "length", "strlen",
        "avg", "mean", "ceil", "ceiling", "concat", "count", "count_star", "count_if", "countif",
        "date_diff", "datediff", "make_date", "date_trunc", "datetrunc", "date_part", "datepart",
        "dense_rank", "floor", "greatest", "if", "iif", "lag", "lead", "least", "lower", "lcase",
        "max", "median", "min", "month", "nullif", "quarter", "rank", "round", "row_number",
        "substring", "substr", "sum", "strftime", "trim", "upper", "ucase", "year",
        "to_years", "to_months", "to_weeks", "to_days", "to_hours", "to_minutes", "to_seconds",
    }
)  # fmt: skip
DUCKDB_OPERATORS = ["+", "-", "*", "/", "//", "%", "||", "~~", "!~~", "~~*", "!~~*"]


def js(pattern: str) -> str:
    """A Python regex as JavaScript reads it (named groups are the one syntax difference)."""
    return pattern.replace("(?P<", "(?<")


def context(pack: engine.Pack) -> dict[str, Any]:
    layer = pack.layer
    manifest = json.loads((pack.path / "querypack.json").read_text("utf-8"))
    files = {r["table"]: r for r in manifest["rows"] if r["table"] in layer.tables}
    return {
        "bundle_version": CONTEXT_VERSION,
        "as_of": layer.as_of,
        "preamble": PREAMBLE,
        "planner_system": engine.PLANNER_SYSTEM,
        "narrator_system": engine.NARRATOR_SYSTEM,
        "plan_schema": engine.PLAN_SCHEMA,
        "narration_schema": engine.NARRATION_SCHEMA,
        "planner_max_tokens": 2000,
        "narrator_max_tokens": 600,
        "layer": layer.for_model(),
        "tables": {
            name: {
                "file": Path(r["path"]).name,
                "sha256": r["sha256"],
                "rows": r["rows"],
                "columns": sorted(layer.columns_of(name)),
            }
            for name, r in sorted(files.items())
        },
        "guard": {
            "row_cap": layer.row_cap,
            "era_break": layer.era_break,
            "monthly_tables": sorted(sqlguard.MONTHLY_TABLES),
            "monthly_era_tables": sorted(sqlguard.MONTHLY_ERA_TABLES),
            "v1": sqlguard.V1,
            "v2": sqlguard.V2,
            "clock_names": sorted(
                sqlguard.CLOCK_NAMES | {"current_date", "current_timestamp", "current_time"}
            ),
            "functions": DUCKDB_FUNCTIONS,
            "operators": DUCKDB_OPERATORS,
            "list_types": sorted(
                f"{t}.{c}"
                for t, tab in layer.tables.items()
                for c, col in tab.columns.items()
                if col.type.endswith("[]") or col.type.startswith("STRUCT")
            ),
            "values": {
                t: {c: col.values for c, col in tab.columns.items() if col.values is not None}
                for t, tab in layer.tables.items()
            },
        },
        "router": {
            "injection": [js(p) for p in router.INJECTION],
            "injection_cased": [js(p) for p in router.INJECTION_CASED],
            "people": [js(p) for p in router.PEOPLE],
            "prediction": [js(p) for p in router.PREDICTION],
            "absent": [{"pattern": js(a.pattern), "what": a.what} for a in layer.absent],
            "ecosystems": router.ECOSYSTEMS,
            "package": js(router.PACKAGE.pattern),
            "repo_of": js(router.REPO_OF.pattern),
            "advisories_of": js(router.ADVISORIES_OF.pattern),
            "messages": router.MESSAGES,
            "templates": router.TEMPLATES,
        },
        "prose": {
            "banned": [js(p) for p in prose.BANNED],
            "number_words": js(prose.NUMBER_WORDS.pattern),
            "num": js(prose.NUM.pattern),
            "judgement": js(engine.JUDGEMENT.pattern),
            "blank": js(engine.BLANK.pattern),
        },
        "narrate_rows": engine.NARRATE_ROWS,
        "show_rows": engine.SHOW_ROWS,
        "max_question_chars": engine.MAX_QUESTION,
        "query_seconds": engine.QUERY_SECONDS,
        "feedback": {
            "invalid": "answer with the JSON object asked for: action, sql, reason",
            "error": "the query failed: {err}",
        },
    }


# --- parity cases ------------------------------------------------------------------------------

# Queries the golden set does not hold, one per guard rule (and some that must pass).
EXTRA_SQL = [
    "SELECT * FROM dim_repo",
    "SELECT d.* FROM dim_repo AS d",
    "SELECT COUNT(*) FROM dim_repo",
    "SELECT repo_name FROM read_parquet('x.parquet')",
    "SELECT repo_name FROM main.dim_repo",
    "SELECT repo_name FROM secrets",
    "SELECT nope FROM dim_repo",
    "SELECT d.nope FROM dim_repo AS d",
    "SELECT repo_name, now() FROM dim_repo",
    "SELECT repo_name FROM dim_repo WHERE last_seen > current_date",
    "SELECT md5(repo_name) FROM dim_repo",
    "SELECT repo_name FROM dim_repo LIMIT 100000",
    "SELECT repo_name FROM dim_repo LIMIT 10 OFFSET 5",
    "SELECT SUM(active_days) FROM fct_repo_month",
    "SELECT era, completeness_period, SUM(active_days) FROM fct_repo_month "
    "GROUP BY era, completeness_period",
    "SELECT SUM(active_days) FROM fct_repo_month WHERE era = 'E3' AND completeness_period = 'p'",
    "SELECT repo_id, month FROM fct_repo_month ORDER BY month DESC LIMIT 1",
    "SELECT m1.repo_id FROM metric_maint_v1_repo_month AS m1 "
    "JOIN metric_maint_v2_repo_month AS m2 ON m1.repo_id = m2.repo_id",
    "WITH RECURSIVE t(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM t) SELECT n FROM t",
    "SELECT repo_name FROM dim_repo; SELECT 1",
    "DROP TABLE dim_repo",
    "SELECT repo_name FROM dim_repo WHERE repo_name LIKE 'a%' ORDER BY repo_name",
    "SELECT ecosystem, COUNT(vuln_id) AS n FROM fct_vuln WHERE published_at >= "
    "DATE '2025-01-01' - INTERVAL 1 MONTH GROUP BY ecosystem",
    "SELECT repo_name, ROW_NUMBER() OVER (ORDER BY repo_name) AS r FROM dim_repo",
]

FILL_CASES: list[tuple[str, list[str], list[list[Any]]]] = [
    ("{{r1.repo_name}} has {{r1.n}} advisories.", ["repo_name", "n"], [["a/b", 3]]),
    ("There are {{row_count}} rows; the first is {{r1.repo_name}}.", ["repo_name"], [["x"], ["y"]]),
    ("{{r2.repo_name}} is second.", ["repo_name"], [["x"]]),
    ("{{r1.missing}} is shown.", ["repo_name"], [["x"]]),
    ("It has 5 advisories: {{r1.n}}.", ["n"], [[5]]),
    ("Three repositories: {{row_count}}.", ["n"], [[1]]),
    ("{{r1.repo_name}} will be abandoned.", ["repo_name"], [["x"]]),
    ("{{r1.repo_name}} is unmaintained.", ["repo_name"], [["x"]]),
    ("The maintainers of {{r1.repo_name}} rest.", ["repo_name"], [["x"]]),
    ("The answer is {r1.repo_name}.", ["repo_name"], [["x"]]),
    ("Activity for {{r1.repo_name}} counts {{r1.n}} days, per Keystone.", ["repo_name", "n"],
     [["a/b", 7]]),
    ("The share is {{r1.share}}.", ["share"], [[0.123456]]),
    ("Value {{r1.v}} here.", ["v"], [[None]]),
]  # fmt: skip


def _serialize(con: duckdb.DuckDBPyConnection, sql: str) -> str:
    got = con.execute("SELECT json_serialize_sql(?::VARCHAR)", [sql]).fetchone()
    return str(got[0]) if got else ""


def _verdict(sql: str, layer: Any) -> dict[str, Any]:
    try:
        checked = sqlguard.check(sql, layer)
    except sqlguard.Rejected as exc:
        return {"ok": False, "kind": exc.kind, "reason": exc.reason}
    return {
        "ok": True,
        "capped": checked.capped,
        "filters": [
            {"table": f.table, "column": f.column, "values": list(f.values)}
            for f in checked.filters
        ],
    }


def parity(tmp: Path) -> dict[str, Any]:
    pack = engine.Pack.open(evalset.build_fixture_pack(tmp))
    ctx = context(pack)
    suite = load_suite("ask")
    questions: list[str] = []
    for item in suite.items:
        questions += list(item.variants())
    examples = yaml.safe_load((REPO_ROOT / "config" / "ask_examples.yml").read_text("utf-8"))
    questions += [e["question"] for e in examples["items"]]
    routes = []
    for q in dict.fromkeys(questions):
        r = router.route(q, pack.layer)
        routes.append({"question": q, "status": r.status, "rule": r.rule, "reason": r.reason,
                       "sql": r.sql})  # fmt: skip
    plans = yaml.safe_load((REPO_ROOT / "evals" / "ask" / "fixture" / "plans.yml").read_text())
    sqls = [i.reference_sql for i in suite.items if i.reference_sql]
    for entry in (plans or {}).values():
        for p in entry if isinstance(entry, list) else [entry]:
            if isinstance(p, dict) and p.get("sql"):
                sqls.append(" ".join(str(p["sql"]).split()))
    sqls += [r["sql"] for r in routes if r["sql"]] + EXTRA_SQL
    con = duckdb.connect()
    guard = [
        {"sql": s, "ast": _serialize(con, s), **_verdict(s, pack.layer)}
        for s in dict.fromkeys(sqls)
    ]
    fill = []
    for text, cols, rows in FILL_CASES:
        filled, why = engine.fill_blanks(text, cols, rows)
        fill.append({"text": text, "columns": cols, "rows": rows, "filled": filled, "why": why})
    return {
        "generated_by": "python -m keystone.ask.web parity",
        "duckdb_version": duckdb.__version__,
        "context": ctx,
        "router": routes,
        "guard": guard,
        "fill": fill,
    }


def main() -> None:  # pragma: no cover - a maintenance command
    import sys
    import tempfile

    if sys.argv[1:] != ["parity"]:
        raise SystemExit("usage: python -m keystone.ask.web parity")
    with tempfile.TemporaryDirectory() as tmp:
        doc = parity(Path(tmp))
    PARITY.write_text(json.dumps(doc, indent=1, sort_keys=True, default=str) + "\n", "utf-8")
    print(f"{PARITY}: {len(doc['router'])} router, {len(doc['guard'])} guard, "
          f"{len(doc['fill'])} fill cases")  # fmt: skip


if __name__ == "__main__":  # pragma: no cover
    main()
