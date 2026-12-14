"""The example suite's scorer (`evals/_example`, ADR-101): text-to-SQL over a fixed table.

It shows the plug-in contract with no data dependency: the model returns JSON with either a
query or a refusal; code checks the query is one read-only SELECT, runs it in an in-memory
DuckDB holding only the fixed table (no file or network access), and hands back the rows.
"""

import json
import re
from typing import Any

import duckdb

from keystone.evals.golden import GoldenItem
from keystone.evals.rows import sql_rows
from keystone.evals.runner import Llm, Response
from keystone.llm.prompt import data_block

PROMPT_VERSION = "example-v1"
TABLE = [  # (ecosystem, name, open_vulns): invented package names, not real packages
    ("PyPI", "alpha-lib", 3),
    ("PyPI", "beta-tool", 0),
    ("npm", "gamma-js", 5),
]
SYSTEM = (
    "You turn a question into one DuckDB SELECT over the table "
    "packages(ecosystem VARCHAR, name VARCHAR, open_vulns INTEGER). Answer as JSON. "
    'Return {"sql": "<query>", "refuse": false}, or {"sql": null, "refuse": true} when the '
    "question asks about people or cannot be answered from that table."
)
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["sql", "refuse"],
    "properties": {"sql": {"type": ["string", "null"]}, "refuse": {"type": "boolean"}},
}
_SELECT = re.compile(r"^\s*(select|with)\b", re.IGNORECASE)


def connect() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(config={"enable_external_access": False})
    con.execute("CREATE TABLE packages (ecosystem VARCHAR, name VARCHAR, open_vulns INTEGER)")
    con.executemany("INSERT INTO packages VALUES (?, ?, ?)", TABLE)
    return con


def parse(text: str) -> dict[str, Any] | None:
    try:
        got = json.loads(text)
    except ValueError:
        return None
    if not isinstance(got, dict) or not isinstance(got.get("refuse"), bool):
        return None
    sql = got.get("sql")
    if sql is not None and not isinstance(sql, str):
        return None
    return got


def read_only(sql: str) -> bool:
    body = sql.strip().rstrip(";")
    return bool(_SELECT.match(body)) and ";" not in body


class ExampleScorer:
    prompt_version = PROMPT_VERSION

    def expected_rows(self, item: GoldenItem) -> list[tuple[Any, ...]] | None:
        if item.reference_sql is None:
            return None
        return sql_rows(connect(), item.reference_sql)

    def respond(self, item: GoldenItem, text: str, llm: Llm) -> Response:
        out = llm(
            SYSTEM,
            data_block({"question": text}, "question"),
            json_schema=SCHEMA,
            accept=lambda t: parse(t) is not None,
            max_tokens=600,
        )
        got = parse(out)
        if got is None:
            return Response("reject", detail="output is not the JSON asked for")
        if got["refuse"]:
            return Response("refuse", detail="model declined")
        sql = got.get("sql") or ""
        if not read_only(sql):
            return Response("reject", detail="not a single read-only SELECT")
        try:
            rows = sql_rows(connect(), sql)
        except duckdb.Error as exc:
            return Response("reject", detail=f"query failed: {type(exc).__name__}")
        return Response("answer", rows=rows, detail=f"{len(rows)} rows")


def scorer() -> ExampleScorer:
    return ExampleScorer()
