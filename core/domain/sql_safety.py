"""
SQL Safety & Sanitization utilities.

Goals:
- Allow ONLY read-only queries (SELECT / WITH ... SELECT)
- Block multi-statement SQL and destructive statements
- Enforce a maximum LIMIT (and inject one if missing)
- (Optional) Restrict queries to an allowlist of tables
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable, Optional, Sequence

import sqlglot
from sqlglot import exp


from core.utils.common import normalize_sql_code


@dataclass(frozen=True)
class SafeSQL:
    sql: str
    dialect: str
    tables: tuple[str, ...]
    limit: Optional[int]


class SQLSafetyError(ValueError):
    pass


class PIIBlockedError(SQLSafetyError):
    """The query would return a personal-data column (ADR 0016)."""


_DISALLOWED_NODE_TYPES: tuple[type[exp.Expression], ...] = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Drop,
    exp.Alter,
    exp.Create,
    exp.Command,  # e.g. PRAGMA / SHOW / other commands
    exp.Transaction,
)

# Functions a read-only analytical query never needs: they stall a connection
# (pg_sleep, sleep, benchmark), change session settings (set_config — it could
# switch statement_timeout off), read server files or large objects, reach other
# databases, signal backends, take locks, or allocate unbounded memory. sqlglot
# parses every one of them as exp.Anonymous, so they are matched by name.
_DISALLOWED_FUNCTIONS = frozenset({
    # PostgreSQL
    "set_config", "current_setting", "pg_read_file", "pg_read_binary_file",
    "pg_ls_dir", "pg_stat_file", "pg_terminate_backend", "pg_cancel_backend",
    "pg_reload_conf", "pg_rotate_logfile", "pg_notify",
    # MySQL
    "sleep", "benchmark", "load_file", "get_lock",
    # SQLite
    "load_extension", "randomblob", "zeroblob",
})
_DISALLOWED_FUNCTION_PREFIXES = (
    "pg_sleep", "pg_advisory", "pg_try_advisory", "lo_", "dblink",
    "query_to_xml", "pg_file",
)

# Schemas an unqualified table name resolves to. A query that names any other
# schema (or a catalog) could reach tables the allowlist never saw, because the
# allowlist compares bare table names.
DEFAULT_ALLOWED_SCHEMAS = frozenset({"public", "main"})


def _parse_single_statement(sql: str, dialect: str) -> exp.Expression:
    try:
        statements = sqlglot.parse(sql, read=dialect)
    except Exception as e:
        raise SQLSafetyError(f"SQL parse failed for dialect={dialect}: {e}") from e

    if not statements:
        raise SQLSafetyError("Empty SQL.")
    if len(statements) != 1:
        raise SQLSafetyError("Only a single SQL statement is allowed.")
    return statements[0]


def _root_query_expr(stmt: exp.Expression) -> exp.Expression:
    # WITH <ctes> SELECT ...  => root is exp.With, query is stmt.this
    if isinstance(stmt, exp.With):
        return stmt.this
    return stmt


def _extract_tables(stmt: exp.Expression) -> tuple[str, ...]:
    tables: list[str] = []
    for t in stmt.find_all(exp.Table):
        # sqlglot tables may have catalog/db; we keep only final name
        name = (t.name or "").strip()
        if name:
            tables.append(name)
    # de-dup stable order
    seen: set[str] = set()
    uniq: list[str] = []
    for n in tables:
        if n not in seen:
            seen.add(n)
            uniq.append(n)
    return tuple(uniq)


def _ensure_limit(stmt: exp.Expression, max_limit: int) -> tuple[exp.Expression, Optional[int]]:
    query = _root_query_expr(stmt)
    if not isinstance(query, exp.Expression):
        return stmt, None

    limit_exp = query.args.get("limit")
    if limit_exp is None:
        query.set("limit", exp.Limit(expression=exp.Literal.number(max_limit)))
        return stmt, max_limit

    # Only a plain integer literal can be trusted to bound the rows. Anything
    # else — LIMIT ALL, LIMIT (SELECT ...), LIMIT 400 + 600, FETCH FIRST ... —
    # is replaced by the cap instead of being left to evaluate at run time.
    # OFFSET is a separate argument and is kept.
    if isinstance(limit_exp, exp.Limit):
        value_exp = limit_exp.expression
    elif isinstance(limit_exp, exp.Fetch) and not _fetch_is_percent(limit_exp):
        value_exp = limit_exp.args.get("count")
    else:
        value_exp = None

    if isinstance(value_exp, exp.Literal) and value_exp.is_int:
        limit_value = min(int(value_exp.name), max_limit)
    else:
        limit_value = max_limit
    query.set("limit", exp.Limit(expression=exp.Literal.number(limit_value)))
    return stmt, limit_value


def _fetch_is_percent(fetch: exp.Fetch) -> bool:
    options = fetch.args.get("limit_options")
    return bool(options is not None and options.args.get("percent"))


def _function_name(node: exp.Expression) -> str:
    if isinstance(node, exp.Anonymous):
        return (node.name or "").lower()
    return ""


def _reject_disallowed_functions(stmt: exp.Expression) -> None:
    for node in stmt.find_all(exp.Anonymous):
        name = _function_name(node)
        if name in _DISALLOWED_FUNCTIONS or name.startswith(_DISALLOWED_FUNCTION_PREFIXES):
            raise SQLSafetyError(f"Function not allowed: {name}")


def _direct_tables(select: exp.Select) -> dict:
    """{alias_or_name (lower): table name} for tables read by this SELECT itself,
    not by a subquery or CTE nested inside it."""
    sources = {}
    for table in select.find_all(exp.Table):
        if table.find_ancestor(exp.Select) is select and table.name:
            sources[(table.alias_or_name or table.name).lower()] = table.name
    return sources


def _under_count(column: exp.Column, projection: exp.Expression) -> bool:
    """True when the column only feeds a COUNT in this projection. COUNT is the
    one aggregate that can never return the value itself (MIN/MAX/STRING_AGG,
    or SUM/AVG over a one-row group, can)."""
    node = column.parent
    while node is not None and node is not projection.parent:
        if isinstance(node, exp.Count):
            return True
        node = node.parent
    return False


def _reject_blocked_output_columns(
    stmt: exp.Expression,
    blocked_column: Callable[[str], bool],
    table_columns: Optional[Callable[[str], Optional[Sequence[str]]]],
) -> None:
    """Personal-data columns may filter, join, group and be counted, but never
    appear in what a SELECT returns — at any nesting level, since an inner
    projection is what an outer one reads."""
    for select in stmt.find_all(exp.Select):
        sources = None
        for projection in select.expressions:
            if projection.is_star:
                if table_columns is None:
                    continue
                if sources is None:
                    sources = _direct_tables(select)
                qualifier = projection.table.lower() if isinstance(projection, exp.Column) else ""
                tables = [sources[qualifier]] if qualifier in sources else (
                    [] if qualifier else list(sources.values()))
                for table in tables:
                    hidden = [c for c in (table_columns(table) or []) if blocked_column(c)]
                    if hidden:
                        raise PIIBlockedError(
                            f"SELECT * on {table} would return personal-data columns "
                            f"({', '.join(hidden[:3])}); list the columns you need instead.")
                continue
            for column in projection.find_all(exp.Column):
                if blocked_column(column.name) and not _under_count(column, projection):
                    raise PIIBlockedError(
                        f"Personal-data column not allowed in the result: {column.name}.")


def _reject_foreign_schemas(stmt: exp.Expression, allowed_schemas: Iterable[str]) -> None:
    allowed = {s.lower() for s in allowed_schemas}
    for table in stmt.find_all(exp.Table):
        if table.catalog:
            raise SQLSafetyError(
                f"Catalog-qualified table not allowed: {table.sql()} — use the bare table name.")
        if table.db and table.db.lower() not in allowed:
            raise SQLSafetyError(
                f"Schema not allowed: {table.db} — use the bare table name.")


def validate_and_sanitize_sql(
    raw_sql: str,
    *,
    dialect: str,
    max_limit: int = 500,
    allowed_tables: Optional[Sequence[str]] = None,
    allowed_schemas: Iterable[str] = DEFAULT_ALLOWED_SCHEMAS,
    blocked_column: Optional[Callable[[str], bool]] = None,
    table_columns: Optional[Callable[[str], Optional[Sequence[str]]]] = None,
) -> SafeSQL:
    """
    Validate SQL is safe (read-only) and return a sanitized SQL string.

    Args:
        raw_sql: SQL string from the model
        dialect: 'sqlite' | 'mysql' | 'postgres' (sqlglot dialect names)
        max_limit: maximum allowed LIMIT (injected if missing, clamped if larger,
            and substituted when it is not a plain integer)
        allowed_tables: optional list of tables that query may reference
        allowed_schemas: schemas a qualified table name may use
        blocked_column: predicate for personal-data column names; such a column
            may not appear in any SELECT list except inside COUNT (raises
            PIIBlockedError)
        table_columns: column names of a table, used to refuse SELECT * over a
            table holding a blocked column; None skips that check
    """
    sql = normalize_sql_code(raw_sql)
    if not sql:
        raise SQLSafetyError("Empty SQL.")

    stmt = _parse_single_statement(sql, dialect=dialect)

    # Reject destructive nodes anywhere in the AST
    for node in stmt.walk():
        if isinstance(node, _DISALLOWED_NODE_TYPES):
            raise SQLSafetyError(f"Disallowed SQL operation: {node.__class__.__name__}")

    # Root must be SELECT/UNION or WITH wrapping a query
    root = _root_query_expr(stmt)
    if not isinstance(root, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
        raise SQLSafetyError("Only read-only SELECT queries are allowed.")

    _reject_disallowed_functions(stmt)
    _reject_foreign_schemas(stmt, allowed_schemas)
    if blocked_column is not None:
        _reject_blocked_output_columns(stmt, blocked_column, table_columns)

    # Optional allowlist of tables. CTE names are query-local, not real tables.
    cte_names = {c.alias_or_name.lower() for c in stmt.find_all(exp.CTE) if c.alias_or_name}
    tables = tuple(t for t in _extract_tables(stmt) if t.lower() not in cte_names)
    if allowed_tables is not None:
        allowed_set = {t.lower() for t in allowed_tables}
        for t in tables:
            if t.lower() not in allowed_set:
                raise SQLSafetyError(f"Table not allowed: {t}")

    # Enforce LIMIT
    stmt, limit_value = _ensure_limit(stmt, max_limit=max_limit)

    # The raw SQL is never a fallback: it would run without the LIMIT just set.
    try:
        sanitized_sql = stmt.sql(dialect=dialect)
    except Exception as e:
        raise SQLSafetyError(f"SQL could not be re-rendered for dialect={dialect}: {e}") from e

    return SafeSQL(sql=sanitized_sql, dialect=dialect, tables=tables, limit=limit_value)


