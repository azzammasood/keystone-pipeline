"""The SQL guard of ask-the-radar (ADR-097): the planner proposes, this decides.

Generic rules (the Roshni pattern):
- exactly one statement, a read-only query (SELECT, a set operation of SELECTs, WITH);
- tables from the semantic layer only (plus the query's own CTEs), never schema-qualified,
  never a table or file function (`read_csv`, a quoted path);
- columns from the referenced tables only (plus the query's own aliases);
- no `SELECT *` or `t.*` (COUNT(*) is fine);
- functions from an allowlist;
- a row cap: a missing LIMIT gets one, a larger one is lowered.

Keystone rules:
- month rows: on a monthly table, `ORDER BY month` with `LIMIT` is rejected, since one month
  can hold several rows (one per era and completeness period) and a LIMIT drops some (ADR-104);
- era: `metric_maint_v1_*` and `metric_maint_v2_*` never in one query (two metric versions are
  never one series), and an aggregate over `fct_repo_month` must group by era or filter one era
  (payloads changed at the 2025-10-07 break);
- as-of: no clock functions; "now" is the pack's as-of date, which the rejection names.

Every rejection carries a kind and a reason in plain words; the reason is the feedback for the
one corrected retry.
"""

from dataclasses import dataclass, field
from typing import Any, cast

import sqlglot
from sqlglot import exp

from keystone.ask.semantic import Layer

ALLOWED_FUNCS = frozenset(
    {
        "And",
        "AnyValue",
        "ArgMax",
        "ArgMin",
        "ArrayContains",
        "ArraySize",
        "Avg",
        "Case",
        "Cast",
        "Ceil",
        "Coalesce",
        "Concat",
        "Count",
        "CountIf",
        "DateDiff",
        "DateFromParts",
        "DateTrunc",
        "DenseRank",
        "Extract",
        "Floor",
        "Greatest",
        "If",
        "Lag",
        "Lead",
        "Least",
        "Length",
        "Lower",
        "Max",
        "Median",
        "Min",
        "Month",
        "Not",
        "Nullif",
        "Or",
        "Quarter",
        "Rank",
        "Round",
        "RowNumber",
        "Substring",
        "Sum",
        "TimeToStr",
        "TimestampTrunc",
        "Trim",
        "TryCast",
        "Upper",
        "Year",
    }
)
ALLOWED_ANONYMOUS = frozenset({"date_part"})
CLOCK_FUNCS = (exp.CurrentDate, exp.CurrentTimestamp, exp.CurrentTime, exp.CurrentDatetime)
CLOCK_NAMES = frozenset({"now", "today", "get_current_time", "get_current_timestamp"})
FORBIDDEN = (exp.DDL, exp.DML, exp.Command, exp.Pragma, exp.Copy, exp.Set, exp.Into)
V1, V2 = "metric_maint_v1_repo_month", "metric_maint_v2_repo_month"
MONTHLY_ERA_TABLES = frozenset({"fct_repo_month"})
MONTHLY_TABLES = frozenset({"fct_repo_month", V1, V2})


class Rejected(Exception):
    def __init__(self, kind: str, reason: str) -> None:
        self.kind = kind
        self.reason = reason
        super().__init__(f"{kind}: {reason}")


@dataclass(frozen=True)
class Filter:
    """A string equality or IN filter on a pack column (for the absent-value check)."""

    table: str
    column: str
    values: tuple[str, ...]


@dataclass(frozen=True)
class Checked:
    sql: str
    tables: frozenset[str]
    filters: tuple[Filter, ...] = field(default=())
    capped: bool = False


def _parse(sql: str) -> exp.Expression:
    try:
        trees = [t for t in sqlglot.parse(sql, read="duckdb") if t is not None]
    except sqlglot.errors.SqlglotError as exc:
        raise Rejected("syntax", f"the SQL does not parse: {str(exc).splitlines()[0]}") from exc
    if len(trees) != 1:
        raise Rejected("read_only", f"exactly one statement is allowed, got {len(trees)}")
    return cast(exp.Expression, trees[0])


def _conjuncts(where: exp.Expression | None) -> list[exp.Expression]:
    """The top-level AND terms of a WHERE (an OR or a NOT is one opaque term)."""
    if where is None:
        return []
    node = where.this if isinstance(where, exp.Where) else where
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.And):
        return _conjuncts(node.this) + _conjuncts(node.expression)
    return [node]


def _pinned(term: exp.Expression, column: str) -> bool:
    """`column = 'literal'` or `column IN ('one')`: one value of the column."""
    if isinstance(term, exp.EQ):
        sides = (term.this, term.expression)
        return any(isinstance(s, exp.Column) and s.name == column for s in sides) and any(
            isinstance(s, exp.Literal) for s in sides
        )
    if isinstance(term, exp.In):
        return (
            isinstance(term.this, exp.Column)
            and term.this.name == column
            and len(term.expressions) == 1
            and isinstance(term.expressions[0], exp.Literal)
        )
    return False


def _filtered(select: exp.Select, column: str) -> bool:
    return any(_pinned(t, column) for t in _conjuncts(select.args.get("where")))


def _grouped(select: exp.Select, column: str) -> bool:
    """`column` is a plain GROUP BY key (not inside an expression)."""
    group = select.args.get("group")
    return group is not None and any(
        isinstance(e, exp.Column) and e.name == column for e in group.expressions
    )


def _own(node: Any, select: exp.Select) -> bool:
    """True when `node` belongs to `select` itself, not to a nested query."""
    up = node.parent
    while up is not None and up is not select:
        if isinstance(up, exp.Query):
            return False
        up = up.parent
    return up is select


def _direct_tables(select: exp.Select) -> list[str]:
    out: list[str] = []
    sources: list[exp.Expression] = []
    src = select.args.get("from_") or select.args.get("from")
    if src is not None:
        sources.append(src.this)
    sources += [j.this for j in select.args.get("joins") or []]
    for s in sources:
        if isinstance(s, exp.Table):
            out.append(s.name)
    return out


def _mixing(tree: exp.Expression, tables: set[str], column: str, among: frozenset[str]) -> bool:
    """True when an aggregate could add up rows with different values of `column`.

    Safe when every SELECT that reads one of `among` pins one value of `column` in a top-level
    AND term of its WHERE; or when every SELECT with an aggregate (or a window) of its own
    groups by `column` as a plain key and every window is partitioned by it."""
    if not tables & among:
        return False
    if not any(True for _ in tree.find_all(exp.AggFunc)):
        return False
    readers = [s for s in tree.find_all(exp.Select) if set(_direct_tables(s)) & among]
    if readers and all(_filtered(s, column) for s in readers):
        return False
    for w in tree.find_all(exp.Window):
        part = w.args.get("partition_by") or []
        if not any(isinstance(e, exp.Column) and e.name == column for e in part):
            return True
    for select in tree.find_all(exp.Select):
        own = [a for a in select.find_all(exp.AggFunc) if _own(a, select)]
        if own and not _grouped(select, column):
            return True
    return False


def _orders_by_month(tree: exp.Expression) -> bool:
    """True when an ORDER BY key is the `month` column (ADR-104)."""
    for order in tree.find_all(exp.Order):
        for key in order.expressions:
            if any(c.name == "month" for c in key.find_all(exp.Column)):
                return True
    return False


def check(sql: str, layer: Layer) -> Checked:
    """The guarded SQL (row cap applied) or `Rejected`."""
    tree = _parse(sql)
    if not isinstance(tree, exp.Query):
        raise Rejected("read_only", f"only a read-only SELECT is allowed, not {tree.key.upper()}")
    for node in tree.walk():
        if isinstance(node, FORBIDDEN):
            raise Rejected("read_only", f"{node.key.upper()} is not allowed; one SELECT only")
        if isinstance(node, exp.Select) and node.args.get("into") is not None:
            raise Rejected("read_only", "SELECT INTO is not allowed")

    with_ = tree.args.get("with_") or tree.args.get("with")
    if with_ is not None and with_.args.get("recursive"):
        raise Rejected("read_only", "recursive queries are not allowed")
    ctes = {c.alias_or_name for c in tree.find_all(exp.CTE)}
    aliases: dict[str, str] = {}  # alias or name -> pack table
    tables: set[str] = set()
    for t in tree.find_all(exp.Table):
        if not isinstance(t.this, exp.Identifier):
            raise Rejected("function", "table or file functions are not allowed; use pack tables")
        if t.args.get("db") is not None or t.args.get("catalog") is not None:
            raise Rejected("allowlist", f"use the bare table name, not {t.sql(dialect='duckdb')}")
        if t.name in ctes:
            continue
        if t.name not in layer.tables:
            known = ", ".join(sorted(layer.tables))
            raise Rejected("allowlist", f"table {t.name!r} is not in the pack (tables: {known})")
        tables.add(t.name)
        aliases[t.alias_or_name] = t.name

    for f in tree.find_all(exp.Func):
        name = f.name.lower() if isinstance(f, exp.Anonymous) else ""
        if isinstance(f, CLOCK_FUNCS) or name in CLOCK_NAMES:
            raise Rejected(
                "as_of",
                f"no clock functions: 'now' means the pack's as-of date, {layer.as_of}; "
                f"write DATE '{layer.as_of}' instead",
            )
        if isinstance(f, exp.Anonymous):
            if name not in ALLOWED_ANONYMOUS:
                raise Rejected("function", f"function {name}() is not allowed")
        elif type(f).__name__ not in ALLOWED_FUNCS:
            raise Rejected("function", f"function {f.sql_name()} is not allowed")

    for star in tree.find_all(exp.Star):
        if not isinstance(star.parent, exp.Count):
            raise Rejected("star", "SELECT * is not allowed; name the columns")

    allowed: set[str] = set()
    for name in tables:
        allowed |= layer.columns_of(name)
    allowed |= {a.alias for a in tree.find_all(exp.Alias)}
    for ta in tree.find_all(exp.TableAlias):
        allowed |= {c.name for c in ta.columns}
    for col in tree.find_all(exp.Column):
        if not col.name:
            continue
        owner = aliases.get(col.table) if col.table else None
        if owner is not None and col.name not in layer.columns_of(owner):
            raise Rejected("allowlist", f"column {col.name!r} is not in table {owner!r}")
        if col.name not in allowed:
            raise Rejected("allowlist", f"column {col.name!r} is not in the tables used")

    if V1 in tables and V2 in tables:
        raise Rejected(
            "era",
            "metric_maint_v1 (eras E1-E2, with a merged flag) and metric_maint_v2 (era E3, "
            "without one) are different metric versions and are never one series; ask for "
            "each version on its own",
        )
    if _mixing(tree, tables, "era", MONTHLY_ERA_TABLES):
        raise Rejected(
            "era",
            "an aggregate over fct_repo_month must GROUP BY era or filter one era "
            f"(era = '...'): payloads changed at the {layer.era_break} break, so counts are "
            "not comparable across it; the answer can be given per era",
        )
    if _mixing(tree, tables, "completeness_period", MONTHLY_TABLES):
        raise Rejected(
            "period",
            "an aggregate over a monthly table must GROUP BY completeness_period or filter one "
            "period: counts are comparable only within one completeness period",
        )

    limit = tree.args.get("limit")
    if limit is not None and tables & MONTHLY_TABLES and _orders_by_month(tree):
        month = f"{layer.as_of[:7]}-01" if layer.as_of else "YYYY-MM-01"
        raise Rejected(
            "period",
            "a month can hold several rows of a monthly table (one per era and completeness "
            "period), so ORDER BY month with LIMIT drops some of them; select the month with "
            f"month = DATE '{month}' (the as-of month) or a range, without LIMIT",
        )

    filters = _filters(tree, aliases, tables, layer)
    capped = False
    cap = layer.row_cap
    if limit is None:
        tree = tree.limit(cap)
        capped = True
    else:
        n = limit.expression
        if not isinstance(limit, exp.Limit) or any(
            v for k, v in limit.args.items() if k != "expression"
        ):
            raise Rejected("row_cap", "only a plain LIMIT <number> is allowed")
        if not (isinstance(n, exp.Literal) and n.is_int):
            raise Rejected("row_cap", "LIMIT must be a whole number")
        if int(n.this) > cap:
            limit.set("expression", exp.Literal.number(cap))
            capped = True
    return Checked(tree.sql(dialect="duckdb"), frozenset(tables), tuple(filters), capped)


def _filters(
    tree: exp.Expression, aliases: dict[str, str], tables: set[str], layer: Layer
) -> list[Filter]:
    def owner(col: exp.Column) -> str | None:
        if col.table:
            return aliases.get(col.table)
        having = sorted(t for t in tables if col.name in layer.columns_of(t))
        return having[0] if having else None

    out: list[Filter] = []
    for select in tree.find_all(exp.Select):
        for term in _conjuncts(select.args.get("where")):
            if isinstance(term, exp.EQ):
                col, lit = term.this, term.expression
                if isinstance(lit, exp.Column):
                    col, lit = lit, col
                if isinstance(col, exp.Column) and isinstance(lit, exp.Literal) and lit.is_string:
                    t = owner(col)
                    if t is not None:
                        out.append(Filter(t, col.name, (lit.this,)))
            elif isinstance(term, exp.In):
                col, lits = term.this, term.expressions
                if (
                    isinstance(col, exp.Column)
                    and lits
                    and all(isinstance(v, exp.Literal) and v.is_string for v in lits)
                ):
                    t = owner(col)
                    if t is not None:
                        out.append(Filter(t, col.name, tuple(v.this for v in lits)))
    return out
