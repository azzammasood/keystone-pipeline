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
- era: `metric_maint_v1_*` and `metric_maint_v2_*` never in one query (two metric versions are
  never one series), and an aggregate over `fct_repo_month` must group by era or filter one era
  (payloads changed at the 2025-10-07 break);
- as-of: no clock functions; "now" is the pack's as-of date, which the rejection names.

Every rejection carries a kind and a reason in plain words; the reason is the feedback for the
one corrected retry.
"""

from dataclasses import dataclass, field
from typing import cast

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


def _era_ok(select: exp.Select) -> bool:
    group = select.args.get("group")
    if group is not None and any(c.name == "era" for c in group.find_all(exp.Column)):
        return True
    where = select.args.get("where")
    if where is None:
        return False
    for eq in where.find_all(exp.EQ):
        sides = (eq.this, eq.expression)
        if any(isinstance(s, exp.Column) and s.name == "era" for s in sides) and any(
            isinstance(s, exp.Literal) for s in sides
        ):
            return True
    for isin in where.find_all(exp.In):
        if (
            isinstance(isin.this, exp.Column)
            and isin.this.name == "era"
            and len(isin.expressions) == 1
        ):
            return True
    return False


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
    for select in tree.find_all(exp.Select):
        direct = set(_direct_tables(select)) & MONTHLY_ERA_TABLES
        if not direct:
            continue
        aggregates = any(e.find(exp.AggFunc) is not None for e in select.expressions)
        if aggregates and not _era_ok(select):
            raise Rejected(
                "era",
                f"an aggregate over {sorted(direct)[0]} must group by era or filter one era: "
                f"payloads changed at the {layer.era_break} break, so counts are not "
                "comparable across it; the answer can be given per era",
            )

    filters = _filters(tree, aliases, tables, layer)
    capped = False
    limit = tree.args.get("limit")
    cap = layer.row_cap
    if limit is None:
        tree = tree.limit(cap)
        capped = True
    else:
        n = limit.expression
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
    for eq in tree.find_all(exp.EQ):
        col, lit = eq.this, eq.expression
        if isinstance(lit, exp.Column):
            col, lit = lit, col
        if isinstance(col, exp.Column) and isinstance(lit, exp.Literal) and lit.is_string:
            t = owner(col)
            if t is not None:
                out.append(Filter(t, col.name, (lit.this,)))
    for isin in tree.find_all(exp.In):
        col = isin.this
        lits = isin.expressions
        if (
            isinstance(col, exp.Column)
            and lits
            and all(isinstance(v, exp.Literal) and v.is_string for v in lits)
        ):
            t = owner(col)
            if t is not None:
                out.append(Filter(t, col.name, tuple(v.this for v in lits)))
    return out
