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


def rows_cover(got: Sequence[Sequence[Any]], want: Sequence[Sequence[Any]]) -> bool:
    """True when the answer has as many rows as the reference and each reference row's values
    are found in its own answer row (ADR-103). An answer may carry more columns than the
    reference (a model that also shows the repository name is right), never fewer, and never
    more or fewer rows. Rows are matched one to one (bipartite matching), so two reference rows
    cannot both claim one answer row."""
    if len(got) != len(want):
        return False
    g = [Counter(_norm(v) for v in row) for row in got]
    w = [Counter(_norm(v) for v in row) for row in want]
    fits = [[j for j, gr in enumerate(g) if not (wr - gr)] for wr in w]
    match: dict[int, int] = {}  # answer row -> reference row

    def place(i: int, seen: set[int]) -> bool:
        for j in fits[i]:
            if j in seen:
                continue
            seen.add(j)
            if j not in match or place(match[j], seen):
                match[j] = i
                return True
        return False

    return all(place(i, set()) for i in range(len(w)))


def sql_rows(con: duckdb.DuckDBPyConnection, sql: str) -> list[tuple[Any, ...]]:
    return [tuple(r) for r in con.execute(sql).fetchall()]
