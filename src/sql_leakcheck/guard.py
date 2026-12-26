"""Decide whether a query can be tested at all, using DuckDB's own parser.

``json_serialize_sql`` accepts only SELECT statements and exposes every table, function and
sampling clause, so nothing here relies on matching SQL text.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import duckdb

from .config import Config, TableName
from .models import LeakcheckError

ALLOWED_TABLE_FUNCTIONS = frozenset({"range", "generate_series", "unnest"})

# Clock expressions have no reliable marker in DuckDB: its stability flag also covers '+' and
# date_trunc, and several of these parse as plain column names. Hence an explicit list.
CLOCK_NAMES = frozenset(
    {
        "clock_timestamp",
        "current_date",
        "current_localtime",
        "current_localtimestamp",
        "current_time",
        "current_timestamp",
        "get_current_time",
        "get_current_timestamp",
        "localtime",
        "localtimestamp",
        "now",
        "pg_conf_load_time",
        "pg_postmaster_start_time",
        "statement_timestamp",
        "today",
        "transaction_timestamp",
        "txid_current",
    }
)


@dataclass
class QueryFacts:
    """What the parser found in a query."""

    tables: set[tuple[str, str]] = field(default_factory=set)
    unstable: list[str] = field(default_factory=list)


def _nodes(tree: object) -> Iterator[dict[str, Any]]:
    stack: list[object] = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            yield node
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)


def _parse(connection: duckdb.DuckDBPyConnection, query: str) -> dict[str, Any]:
    try:
        row = connection.execute("SELECT json_serialize_sql(?)", [query]).fetchone()
        parsed: dict[str, Any] = json.loads(row[0]) if row else {"error": True}
    except (duckdb.Error, RecursionError) as error:
        raise LeakcheckError(f"DuckDB cannot parse the query: {_first_line(error)}") from None
    if parsed.get("error"):
        message = str(parsed.get("error_message", "unknown error"))
        if "Only SELECT" in message:
            message = "only a single SELECT statement can be tested"
        position = parsed.get("position")
        if position is not None and str(position).isdigit():
            line = query.encode()[: int(position)].count(b"\n") + 1
            message = f"line {line}: {message}"
        if "{{" in query or "{%" in query:
            message += ". It looks like a template; render it to plain SQL first"
        raise LeakcheckError(f"cannot test this query: {message}")
    return parsed


def _first_line(error: BaseException) -> str:
    return (str(error).strip() or type(error).__name__).splitlines()[0]


def inspect_query(connection: duckdb.DuckDBPyConnection, query: str, config: Config) -> QueryFacts:
    """Refuse unsafe queries, and report the declared tables and unstable parts of the rest."""
    if not query.strip():
        raise LeakcheckError("the query is empty")
    if "\0" in query:
        raise LeakcheckError("the query contains a NUL character, so it may not be a text file")
    parsed = _parse(connection, query)
    statements = parsed.get("statements", [])
    if len(statements) != 1:
        raise LeakcheckError(
            "the query is empty" if not statements else "the file must contain exactly one query"
        )

    volatile = {
        str(name).casefold()
        for (name,) in connection.execute(
            "SELECT DISTINCT function_name FROM duckdb_functions() WHERE stability = 'VOLATILE'"
        ).fetchall()
    }
    declared = {TableName.parse(name).key for name in (config.examples.table, *config.sources)}
    nodes = list(_nodes(statements[0]))
    ctes = {
        str(entry.get("key", "")).casefold()
        for node in nodes
        for entry in (node.get("cte_map") or {}).get("map", [])
    }

    facts = QueryFacts()
    unstable: set[str] = set()
    for node in nodes:
        # "type" can also hold a nested data type, which is not a node kind.
        kind = str(node.get("type"))
        if node.get("sample"):
            unstable.add("sampling")
        if kind == "SHOW_REF":
            raise LeakcheckError("cannot test DESCRIBE, SHOW or SUMMARIZE")
        if kind == "TABLE_FUNCTION":
            name = str((node.get("function") or {}).get("function_name", "")).casefold()
            if name not in ALLOWED_TABLE_FUNCTIONS:
                raise LeakcheckError(
                    f"the table function {name}() is not allowed: it could read data that "
                    "the cutoffs do not control"
                )
        if kind == "BASE_TABLE":
            _add_table(node, ctes, declared, facts)
        if kind in {"VALUE_PARAMETER", "PARAMETER"}:
            raise LeakcheckError("the query has parameters; replace them with values first")
        function = str(node.get("function_name") or "").casefold()
        if function in volatile or function in CLOCK_NAMES:
            unstable.add(f"{function}()")
        if function == "age" and len(node.get("arguments") or node.get("children") or []) == 1:
            unstable.add("age() with one argument")
        names = node.get("column_names") or []
        if kind == "COLUMN_REF" and len(names) == 1 and str(names[0]).casefold() in CLOCK_NAMES:
            unstable.add(str(names[0]).casefold())
    facts.unstable = sorted(unstable)
    return facts


def _add_table(
    node: dict[str, Any],
    ctes: set[str],
    declared: set[tuple[str, str]],
    facts: QueryFacts,
) -> None:
    catalog = str(node.get("catalog_name") or "")
    schema = str(node.get("schema_name") or "")
    table = str(node.get("table_name") or "")
    key = ((schema or "main").casefold(), table.casefold())
    if not catalog and key in declared:
        facts.tables.add(key)
        return
    if not catalog and not schema and table.casefold() in ctes:
        return
    full = ".".join(part for part in (catalog, schema, table) if part)
    raise LeakcheckError(
        f"the query reads '{full}', which the config does not declare. Add it under 'sources' "
        "(use 'static: true' if it never changes)"
    )
