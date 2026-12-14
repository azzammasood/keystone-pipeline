"""Result rows compared as data, never SQL text (ADR-101).

Two queries are equivalent for an eval when they return the same multiset of rows: column
names and row order are ignored (unless a scorer sorts first), floats are rounded so that
`AVG` on two engines agrees, and decimals, dates and times are compared by value.
"""

from collections import Counter
from collections.abc import Iterable, Sequence
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

import duckdb

DIGITS = 6  # significant digits kept for floats


def _norm(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, float):
        if value != value:  # NaN
            return "NaN"
        if float(value).is_integer() and abs(value) < 2**53:
            return int(value)
        return float(f"{value:.{DIGITS}g}")
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return tuple(_norm(v) for v in value)
    if isinstance(value, dict):
        return tuple(sorted((str(k), _norm(v)) for k, v in value.items()))
    return value


def normalise(rows: Iterable[Sequence[Any]]) -> Counter[tuple[Any, ...]]:
    return Counter(tuple(_norm(v) for v in row) for row in rows)


def same_rows(got: Iterable[Sequence[Any]], want: Iterable[Sequence[Any]]) -> bool:
    return normalise(got) == normalise(want)


def sql_rows(con: duckdb.DuckDBPyConnection, sql: str) -> list[tuple[Any, ...]]:
    return [tuple(r) for r in con.execute(sql).fetchall()]
