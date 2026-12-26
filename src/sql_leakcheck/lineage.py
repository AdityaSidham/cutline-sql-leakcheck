"""Find out whether a column is used as a join key, following aliases, CTEs and subqueries.

Raising values in a join key would change which rows match, not what they contain. The answer
errs on the side of refusing: anything that cannot be traced counts as a possible key.
"""

from __future__ import annotations

import logging

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, traverse_scope

from .config import TableName

logging.getLogger("sqlglot").setLevel(logging.CRITICAL)

_COMPARISONS = (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.NullSafeEQ, exp.NullSafeNEQ)


class Untraceable(Exception):
    """The column could not be followed with certainty."""


def key_use(query: str, table: str, column: str) -> str | None:
    """Why ``table.column`` must not be raised, or None if it is clearly not a key."""
    try:
        tree = sqlglot.parse_one(query, read="duckdb")
        return _Trace(tree, TableName.parse(table).key, column.casefold()).key_use()
    except Untraceable as error:
        return f"it could not be traced through the query with certainty ({error})"
    except (SqlglotError, RecursionError, ValueError, KeyError, AttributeError, TypeError):
        return "it could not be traced through the query with certainty"


def _is_table(table: exp.Table, key: tuple[str, str]) -> bool:
    return ((table.db or "main").casefold(), table.name.casefold()) == key


class _Trace:
    def __init__(self, tree: exp.Expr, key: tuple[str, str], column: str) -> None:
        self._tree = tree
        self._key = key
        self._column = column
        self._scopes = list(traverse_scope(tree))
        self._outputs: dict[int, set[str]] = {}
        self._active: set[int] = set()

    def key_use(self) -> str | None:
        tainted: set[int] = set()
        for scope in self._scopes:
            carriers = self._carriers(scope)
            self._refuse_unclear(scope, carriers)
            for column in scope.columns:
                if self._is_tainted(column, scope):
                    tainted.add(id(column))
            for join in scope.expression.args.get("joins") or []:
                names = {name.name.casefold() for name in join.args.get("using") or []}
                if any(names & columns for columns in carriers.values()):
                    return f"it is a join key (USING on line {_line(join)})"

        def touches(node: exp.Expr | None) -> bool:
            return node is not None and any(id(c) in tainted for c in node.find_all(exp.Column))

        def has_column(node: exp.Expr | None) -> bool:
            return node is not None and node.find(exp.Column) is not None

        for node in self._tree.find_all(*_COMPARISONS, exp.In, exp.Between):
            if isinstance(node, exp.In):
                other = [node.args.get("query"), node.args.get("unnest"), *node.expressions]
                sides = [node.this, *other]
            elif isinstance(node, exp.Between):
                sides = [node.this, node.args.get("low"), node.args.get("high")]
            else:
                sides = [node.this, node.expression]
            if any(touches(side) for side in sides) and sum(map(has_column, sides)) > 1:
                return (
                    f"it is compared with another column (line {_line(node)}), so it may be a key"
                )
        return None

    def _names(self, source: object) -> set[str]:
        """Output columns of a source that carry the raised column."""
        if isinstance(source, exp.Table):
            return {self._column} if _is_table(source, self._key) else set()
        return self._scope_outputs(source) if isinstance(source, Scope) else set()

    def _carriers(self, scope: Scope, inner: bool = False) -> dict[str, set[str]]:
        """Sources of a scope that expose the raised column, and under which names.

        ``inner`` is set when looking outwards from a nested scope. That scope cannot refer to
        its own output, so it is skipped rather than mistaken for recursion.
        """
        used = {}
        for alias, (_, source) in scope.selected_sources.items():
            if inner and isinstance(source, Scope) and id(source.expression) in self._active:
                continue
            used[alias.casefold()] = self._names(source)
        return {alias: names for alias, names in used.items() if names}

    def _is_tainted(self, column: exp.Column, scope: Scope) -> bool:
        name, table = column.name.casefold(), column.table.casefold()
        current: Scope | None = scope
        while current is not None:
            carriers = self._carriers(current, inner=current is not scope)
            if not table and name in carriers:
                raise Untraceable(f"'{column.name}' is used as a whole row")
            matches = [names for alias, names in carriers.items() if not table or alias == table]
            if any(name in names for names in matches):
                return True
            if table in {alias.casefold() for alias in current.selected_sources}:
                return False  # a local alias hides any outer one with the same name
            current = current.parent
        return False

    def _scope_outputs(self, scope: Scope) -> set[str]:
        key = id(scope.expression)
        if key in self._outputs:
            return self._outputs[key]
        if key in self._active:
            raise Untraceable("recursive query")
        self._active.add(key)
        try:
            self._outputs[key] = self._renamed(scope, self._select_outputs(scope))
        finally:
            self._active.discard(key)
        return self._outputs[key]

    def _select_outputs(self, scope: Scope) -> set[str]:
        expression = scope.expression
        if isinstance(expression, exp.SetOperation):
            branches = [self._scope_outputs(branch) for branch in scope.set_operation_scopes]
            if not any(branches):
                return set()
            if expression.args.get("by_name"):
                raise Untraceable("set operation by name")
            names: set[str] = set()
            columns = [_selects(branch.expression) for branch in scope.set_operation_scopes]
            if any(item.is_star for branch in columns for item in branch):
                raise Untraceable("set operation with *")
            for branch, tainted in zip(columns, branches, strict=True):
                for position, item in enumerate(branch):
                    if item.alias_or_name.casefold() in tainted:
                        names.add(columns[0][position].alias_or_name.casefold())
            return names
        if not isinstance(expression, exp.Select):
            if any(self._names(source) for source in scope.sources.values()):
                raise Untraceable(f"{type(expression).__name__.lower()} is not supported")
            return set()
        carriers = self._carriers(scope)
        found: set[str] = set()
        for item in expression.selects:
            if item.is_star:
                table = item.table.casefold() if isinstance(item, exp.Column) else ""
                for alias, names in carriers.items():
                    if not table or alias == table:
                        found |= names
            elif any(self._is_tainted(c, scope) for c in _own_columns(item, scope)):
                found.add(item.alias_or_name.casefold())
        return found

    def _renamed(self, scope: Scope, names: set[str]) -> set[str]:
        """Apply a column list such as ``WITH r(a, b) AS`` or ``AS r(a, b)``."""
        parent = scope.expression.parent
        alias = parent.args.get("alias") if parent is not None else None
        listed = alias.args.get("columns") if isinstance(alias, exp.TableAlias) else None
        if not listed or not names:
            return names
        items = _selects(scope.expression)
        if any(item.is_star for item in items):
            raise Untraceable("column list over *")
        renamed = set()
        for position, item in enumerate(items):
            if item.alias_or_name.casefold() in names:
                target = listed[position] if position < len(listed) else item
                renamed.add(target.alias_or_name.casefold())
        return renamed

    def _refuse_unclear(self, scope: Scope, carriers: dict[str, set[str]]) -> None:
        if not carriers:
            return
        expression = scope.expression
        for join in expression.args.get("joins") or []:
            if str(join.args.get("method") or "").upper() in {"NATURAL", "POSITIONAL"}:
                raise Untraceable(f"{join.args['method'].lower()} join")
        for _, (node, _) in scope.selected_sources.items():
            alias = node.args.get("alias")
            if isinstance(node, exp.Table) and (
                node.args.get("pivots") or (alias is not None and alias.args.get("columns"))
            ):
                raise Untraceable("renamed or pivoted table")
        for star in expression.find_all(exp.Star):
            if any(star.args.get(key) for key in ("except_", "except", "replace", "rename")):
                raise Untraceable("* with EXCLUDE, REPLACE or RENAME")
        if expression.find(exp.Columns) is not None:
            raise Untraceable("COLUMNS(...)")


def _own_columns(item: exp.Expr, scope: Scope) -> list[exp.Column]:
    """Columns of an output expression, including those inside its nested subqueries."""
    if item.find(exp.Query) is not None:
        raise Untraceable("subquery in an output column")
    return list(item.find_all(exp.Column))


def _selects(node: exp.Expr) -> list[exp.Expr]:
    return list(node.selects) if isinstance(node, exp.Query) else []


def _line(node: exp.Expr) -> int:
    lines = [part.meta["line"] for part in node.find_all(exp.Identifier) if "line" in part.meta]
    return min(lines, default=1)
