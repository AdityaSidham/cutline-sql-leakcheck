"""LEAK001: a join from the training examples to a time-based source without a time bound.

Each use of a time-based source gets one verdict about that join only. The rule claims
something only for shapes it fully understands; everything else is NOT ANALYZED.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass

import duckdb
import sqlglot
from sqlglot import exp
from sqlglot.dialects.duckdb import DuckDB
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, traverse_scope
from sqlglot.tokenizer_core import TokenType

from .config import Config, Source, TableName
from .guard import inspect_query
from .models import CheckResult, CheckVerdict, JoinResult, LeakcheckError
from .sandbox import quote
from .source import SourceText

logging.getLogger("sqlglot").setLevel(logging.CRITICAL)

_INEQUALITIES = (exp.LT, exp.LTE, exp.GT, exp.GTE, exp.Between)
_COMPARISONS = (*_INEQUALITIES, exp.EQ, exp.NEQ, exp.NullSafeEQ, exp.NullSafeNEQ)
_EITHER = (exp.Or, exp.Xor)
_CLAUSES = (exp.Select, exp.Group, exp.Order, exp.Where, exp.Having, exp.And, exp.Tuple)
_STAR_CHANGES = ("except", "except_", "replace", "rename")


class _NotAnalyzed(Exception):
    """The query leaves the shapes this rule understands. The message says why."""


@dataclass(frozen=True)
class _Reference:
    """A table reference, the SELECT that uses it, and what it resolves to."""

    node: exp.Expr
    alias: str
    scope: Scope
    source: exp.Table | Scope


@dataclass(frozen=True)
class _Joined:
    """A time-based source as seen by the SELECT that joins it."""

    name: str
    config: Source
    reference: _Reference
    table: exp.Table
    clocks: frozenset[str]
    events: frozenset[str]
    shown: str
    cte: _Reference | None

    @property
    def alias(self) -> str:
        return self.reference.alias

    @property
    def clock(self) -> str:
        """The arrival time as this SELECT must write it."""
        return f"{_sql(self.reference.node.alias_or_name)}.{_sql(self.shown)}"


def check(query: str, config: Config) -> CheckResult:
    """Give one verdict for every use of a time-based source."""
    with duckdb.connect(config={"threads": "1"}) as connection:
        facts = inspect_query(connection, query, config)
    try:
        result = _Checker(query, config).run()
    except (SqlglotError, RecursionError) as error:
        first = (str(error) or type(error).__name__).splitlines()[0]
        raise LeakcheckError(
            f"the static rule cannot parse this query ({first}). Run 'verify' instead"
        ) from None
    used = {name for name in config.timed if TableName.parse(name).key in facts.tables}
    missed = sorted(used - {join.source for join in result.joins})
    if missed:  # DuckDB sees a table that sqlglot does not, so silence would be a false pass
        raise LeakcheckError(
            f"the two SQL parsers disagree about {', '.join(missed)}. Run 'verify' instead"
        )
    return result


class _Checker:
    def __init__(self, query: str, config: Config) -> None:
        self._config = config
        self._text = SourceText(query)
        self._tree = sqlglot.parse_one(query, read="duckdb")
        self._scopes = list(traverse_scope(self._tree))
        self._references = [
            _Reference(node, alias.casefold(), scope, source)
            for scope in self._scopes
            for alias, (node, source) in scope.selected_sources.items()
        ]
        self._column_scope: dict[int, Scope] = {}
        for scope in self._scopes:  # inner scopes come first and win
            for column in scope.columns:
                self._column_scope.setdefault(id(column), scope)
        self._cutoff = config.examples.cutoff.casefold()

    def run(self) -> CheckResult:
        timed = {TableName.parse(name).key: name for name in self._config.timed}
        ctes = {
            id(reference.node)
            for reference in self._references
            if isinstance(reference.source, Scope)
        }
        results: list[JoinResult] = []
        for table in self._tree.find_all(exp.Table):
            name = timed.get(_key(table))
            if name is not None and id(table) not in ctes:
                results += self._table(table, name)
        return CheckResult(sorted(results, key=lambda r: (r.line, r.column, r.alias)))

    def _table(self, table: exp.Table, name: str) -> Iterator[JoinResult]:
        """One verdict per join that reads this table, directly or through a CTE."""
        source = self._config.sources[name]
        reference = next((r for r in self._references if r.node is table), None)
        try:
            if reference is None:
                raise _NotAnalyzed("this use of the table is not supported")
            self._refuse_query_shape()
            joined = self._direct(reference, name, source, table)
        except _NotAnalyzed as why:
            yield self._result(CheckVerdict.NOT_ANALYZED, name, table, table, str(why))
            return
        if joined is not None:
            yield self._join(joined)
            return
        try:
            uses = self._through_cte(reference, name, source, table)
        except _NotAnalyzed as why:
            yield self._result(CheckVerdict.NOT_ANALYZED, name, table, table, str(why))
            return
        for use in uses:
            yield self._join(use)

    # Query-wide guards

    def _refuse_query_shape(self) -> None:
        key = self._config.examples.name.key
        uses = [r for r in self._references if isinstance(r.source, exp.Table)]
        count = sum(_key(r.source) == key for r in uses if isinstance(r.source, exp.Table))
        if count == 0:
            raise _NotAnalyzed("the query does not read the examples table")
        if count > 1:
            raise _NotAnalyzed("the query uses the examples table more than once")
        if (union := self._tree.find(exp.SetOperation)) is not None:
            raise _NotAnalyzed(f"set operations are not supported (line {self._line(union)})")
        if (window := self._tree.find(exp.Window)) is not None:
            raise _NotAnalyzed(
                f"window functions can combine rows across examples (line {self._line(window)})"
            )
        for where in self._tree.find_all(exp.Where):
            if (either := where.find(*_EITHER)) is not None:
                raise _NotAnalyzed(f"a WHERE clause contains OR (line {self._line(either)})")

    def _refuse_join_kinds(self, select: exp.Expr) -> None:
        for join in select.args.get("joins") or []:
            side, kind = _word(join, "side"), _word(join, "kind")
            line = self._line(join)
            if side in {"RIGHT", "FULL"} or kind == "CROSS":
                raise _NotAnalyzed(f"a {side or kind} JOIN is not supported (line {line})")
            if not any(join.args.get(key) for key in ("on", "using", "method")):
                raise _NotAnalyzed(f"a join without a condition is not supported (line {line})")

    # Finding the join

    def _reads_examples(self, scope: Scope) -> str | None:
        """The alias of the examples table, if this SELECT starts from it."""
        select = scope.expression
        start = select.args.get("from_") or select.args.get("from")
        if not isinstance(select, exp.Select) or start is None:
            return None
        table = start.this
        reference = next((r for r in self._references if r.node is table), None)
        if (
            reference is None
            or not isinstance(reference.source, exp.Table)
            or _key(reference.source) != self._config.examples.name.key
            or _decorated(table)
        ):
            return None
        return reference.alias

    def _direct(
        self, reference: _Reference, name: str, source: Source, table: exp.Table
    ) -> _Joined | None:
        scope = reference.scope
        if self._reads_examples(scope) is None:
            if scope.is_cte:
                return None
            raise _NotAnalyzed(_why_not_joined(scope))
        clock = frozenset({source.clock.casefold()})
        return _Joined(name, source, reference, table, clock, _events(source), source.clock, None)

    def _through_cte(
        self, inner: _Reference | None, name: str, source: Source, table: exp.Table
    ) -> list[_Joined]:
        assert inner is not None
        outputs = _projection(inner)
        clocks = frozenset(out for out, base in outputs.items() if base == source.clock.casefold())
        events = frozenset(out for out, base in outputs.items() if base in _events(source))
        written = {item.alias_or_name.casefold(): item.alias_or_name for item in _selects(inner)}
        shown = written[min(clocks)] if clocks else source.clock
        if "*" in outputs:
            clocks, events, shown = (
                frozenset({source.clock.casefold()}),
                _events(source),
                source.clock,
            )
        uses = [
            reference
            for reference in self._references
            if isinstance(reference.source, Scope)
            and reference.source.expression is inner.scope.expression
        ]
        if not uses:
            raise _NotAnalyzed("this CTE is never used")
        return [_Joined(name, source, use, table, clocks, events, shown, inner) for use in uses]

    # Judging one join

    def _join(self, joined: _Joined) -> JoinResult:
        node = joined.reference.node
        try:
            if joined.cte is not None:
                self._refuse_cte_use(joined.reference)
            return self._judge(joined)
        except _NotAnalyzed as why:
            verdict = CheckVerdict.NOT_ANALYZED
            return self._result(verdict, joined.name, node, joined.table, str(why), joined)

    def _refuse_cte_use(self, use: _Reference) -> None:
        if self._reads_examples(use.scope) is not None:
            return
        if use.scope.is_cte:
            raise _NotAnalyzed("it is more than one CTE deep")
        raise _NotAnalyzed(f"in the place where its CTE is used, {_why_not_joined(use.scope)}")

    def _judge(self, joined: _Joined) -> JoinResult:
        node, scope = joined.reference.node, joined.reference.scope
        select = scope.expression
        self._refuse_join_kinds(select)
        joins = select.args.get("joins") or []
        join = next((join for join in joins if join.this is node), None)
        if join is None or _decorated(node) or (join.args.get("method") or "") != "":
            raise _NotAnalyzed("this kind of join is not supported")
        if _word(join, "kind") not in {"", "INNER", "OUTER"}:
            raise _NotAnalyzed(f"a {_word(join, 'kind')} JOIN is not supported")
        examples = str(self._reads_examples(scope))

        def direct(condition: exp.Expr, names: frozenset[str]) -> bool:
            """``source.time <= examples.cutoff`` or ``<``, in either order, and nothing else."""
            if isinstance(condition, exp.LT | exp.LTE):
                early, late = condition.this, condition.expression
            elif isinstance(condition, exp.GT | exp.GTE):
                early, late = condition.expression, condition.this
            else:
                return False
            return _is_column(early, joined.alias, names) and _is_column(
                late, examples, frozenset({self._cutoff})
            )

        on = _conjuncts(join.args.get("on"))
        where = _conjuncts(where_node.this if (where_node := select.args.get("where")) else None)
        in_where = any(direct(condition, joined.clocks) for condition in where)
        if in_where or any(direct(condition, joined.clocks) for condition in on):
            self._refuse_mixed_examples(scope, examples)
            note = None
            if _word(join, "side") == "LEFT" and not any(direct(c, joined.clocks) for c in on):
                note = (
                    "the bound is in WHERE, so examples with no matching history are dropped. "
                    "Move it into ON to keep them"
                )
            message = f"{joined.clock} is bounded by the cutoff. This covers this join only"
            return self._result(
                CheckVerdict.NO_FINDING, joined.name, node, joined.table, message, joined, note
            )

        times = joined.clocks | joined.events | {self._cutoff}
        used = {n.name.casefold() for n in join.args.get("using") or []}
        if used & times:
            raise _NotAnalyzed(f"USING includes a time column (line {self._line(join)})")
        by_event = False
        allowed: set[int] = set()
        for condition in on:
            if direct(condition, joined.events):
                by_event = True
            elif not _is_plain(condition, times):
                raise _NotAnalyzed(
                    f"this join condition is not supported: {_short(condition)} "
                    f"(line {self._line(condition)})"
                )
            allowed |= {id(column) for column in condition.find_all(exp.Column)}
        for condition in where:
            if direct(condition, joined.events):
                by_event = True
                allowed |= {id(column) for column in condition.find_all(exp.Column)}
        self._refuse_bound_elsewhere(joined, join, allowed)
        return self._leak(joined, examples, by_event)

    def _refuse_mixed_examples(self, scope: Scope, alias: str) -> None:
        """A bounded row is safe only for its own example, so rows must not reach other examples.

        Follow the joined rows to the final SELECT. While every step passes the example's ID on as
        a plain column, SQL itself guarantees that no step grouped several examples together.
        """
        names = [name.casefold() for name in self._config.examples.id]
        while True:
            select = scope.expression
            line = self._line(select)
            group = select.args.get("group")
            if group is not None and group.find(exp.GroupingSets, exp.Rollup, exp.Cube):
                raise _NotAnalyzed(f"grouping sets can combine examples (line {line})")
            names = [_carried(select, alias, name, line) for name in names]
            if scope.is_root:
                return
            uses = [
                reference
                for reference in self._references
                if isinstance(reference.source, Scope) and reference.source.expression is select
            ]
            if len(uses) != 1:
                raise _NotAnalyzed(
                    f"the result of the SELECT on line {line} is not read exactly once, so rows "
                    "bounded for one example may reach another"
                )
            [use] = uses
            holder = select.parent.args.get("alias") if select.parent is not None else None
            if not (use.scope.is_root or use.scope.is_cte or use.scope.is_derived_table) or (
                isinstance(holder, exp.TableAlias) and holder.args.get("columns")
            ):
                raise _NotAnalyzed(
                    f"the result of the SELECT on line {line} is used in a way that may combine "
                    "examples"
                )
            scope, alias = use.scope, use.alias

    def _leak(self, joined: _Joined, examples: str, by_event: bool) -> JoinResult:
        clock = joined.config.clock
        start = joined.reference.scope.expression.args
        written = (start.get("from_") or start["from"]).this.alias_or_name
        cutoff = f"{_sql(written)}.{_sql(self._config.examples.cutoff)}"
        if by_event:
            problem = (
                f"the join to {joined.name} is bounded on event time, but this source is known by "
                f"{clock}. A row that happened before the cutoff and arrived after it is still used"
            )
        else:
            problem = (
                f"the join to {joined.name} has no time bound, so examples can match rows that "
                "became known after their cutoff"
            )
        node = joined.reference.node
        if not joined.clocks:
            fix = f"Select {_sql(clock)} in the CTE, then bound it in ON with <= {cutoff}"
        elif node.parent is not None and node.parent.args.get("using"):
            bound = f"{joined.clock} <= {cutoff}"
            fix = f"USING cannot hold a bound, so rewrite it as ON and add: AND {bound}"
        else:
            fix = f"Add to ON: AND {joined.clock} <= {cutoff}"
        return self._result(
            CheckVerdict.LEAK001, joined.name, node, joined.table, f"{problem}. {fix}", joined
        )

    def _refuse_bound_elsewhere(self, joined: _Joined, join: exp.Expr, allowed: set[int]) -> None:
        """A FILTER, a CASE or a later step may hold the bound, so other uses of a time stop us."""
        for star in self._tree.find_all(exp.Star):
            if any(star.args.get(key) for key in _STAR_CHANGES):
                raise _NotAnalyzed(f"* with changes is not supported (line {self._line(star)})")
        if self._tree.find(exp.Columns) is not None:
            raise _NotAnalyzed("COLUMNS(...) is not supported")
        if any(alias.args.get("columns") for alias in self._tree.find_all(exp.TableAlias)):
            raise _NotAnalyzed("a column list after an alias is not supported")
        times = joined.clocks | joined.events
        for column in self._tree.find_all(exp.Column):
            if id(column) in allowed:
                continue
            name, line = column.name.casefold(), self._line(column)
            if name == joined.alias and not column.table:
                raise _NotAnalyzed(f"{column.name} is used as a whole row (line {line})")
            if name in times and self._may_be(column, joined):
                raise _NotAnalyzed(
                    f"{column.sql()} is also used on line {line}, which may bound it"
                )
            if name == self._cutoff and self._may_bound(column, joined, join):
                raise _NotAnalyzed(f"the cutoff is also used in a condition on line {line}")
        for node in self._tree.find_all(*_COMPARISONS, exp.In, exp.Exists):
            columns = [c for c in node.find_all(exp.Column) if id(c) not in allowed]
            if any(self._may_be(c, joined) for c in columns) and not _is_plain(node, frozenset()):
                raise _NotAnalyzed(
                    f"this condition may bound the join: {_short(node)} (line {self._line(node)})"
                )

    def _may_be(self, column: exp.Column, joined: _Joined) -> bool:
        """Whether a column could carry a time of this join, erring towards yes."""
        if joined.cte is not None and column.find_ancestor(exp.CTE) is not None:
            home = self._column_scope.get(id(column))
            if home is not None and home.expression is joined.cte.scope.expression:
                return False  # the CTE's own select list
        scope = self._column_scope.get(id(column))
        table = column.table.casefold()
        while scope is not None:
            local = [r for r in self._references if r.scope is scope]
            matches = [r for r in local if r.alias == table] if table else local
            if len(matches) == 1:
                [found] = matches
                if found.node is joined.reference.node:
                    return True
                if isinstance(found.source, exp.Table):
                    return False
                if joined.cte and found.source.expression is joined.cte.scope.expression:
                    return False  # another use of the same CTE
                return self._contains(found.source, joined.reference.scope)
            if matches:
                return True
            scope = scope.parent
        return True

    def _contains(self, outer: Scope, target: Scope) -> bool:
        """Whether ``outer`` is built, directly or indirectly, from the SELECT with our join."""
        seen: set[int] = set()
        stack = [outer]
        while stack:
            scope = stack.pop()
            if id(scope.expression) in seen:
                continue
            seen.add(id(scope.expression))
            if any(node is target.expression for node in scope.expression.walk()):
                return True
            stack += [source for source in scope.sources.values() if isinstance(source, Scope)]
        return False

    def _may_bound(self, column: exp.Column, joined: _Joined, join: exp.Expr) -> bool:
        """Whether this use of the cutoff could limit our join.

        An expression over the examples table alone, such as ``month(e.cutoff)``, cannot.
        """
        whole: exp.Expr = column
        while whole.parent is not None and not isinstance(whole.parent, _CLAUSES):
            whole = whole.parent
        tables = {c.table.casefold() for c in whole.find_all(exp.Column)}
        if tables == {column.table.casefold()} - {""} and whole.find(exp.Query) is None:
            return False
        other = column.find_ancestor(exp.Join)
        if other is None or other is join or other.parent is not joined.reference.scope.expression:
            return True
        # Another join's condition matters only if it mentions our table.
        return any(
            not c.table or c.table.casefold() == joined.alias for c in other.find_all(exp.Column)
        )

    # Output

    def _line(self, node: exp.Expr) -> int:
        return self._text.of_node(node)[0]

    def _result(
        self,
        verdict: CheckVerdict,
        name: str,
        node: exp.Expr,
        table: exp.Table,
        message: str,
        joined: _Joined | None = None,
        note: str | None = None,
    ) -> JoinResult:
        in_join = isinstance(node.parent, exp.Join)
        line, column = self._text.of_join(node) if in_join else self._text.of_node(node)
        alias = joined.alias if joined else node.alias_or_name.casefold()
        trace: tuple[str, ...] = ()
        if joined is not None:
            end = f"{joined.name}.{joined.config.clock}"
            if joined.clocks:
                trace = (joined.clock, end)
            else:
                trace = (alias, f"{joined.name} ({joined.config.clock} is not selected by the CTE)")
        return JoinResult(verdict, name, alias, line, column, message, trace, note)


def _key(table: exp.Expr) -> tuple[str, str]:
    schema = table.db if isinstance(table, exp.Table) else ""
    return ((schema or "main").casefold(), table.name.casefold())


def _word(join: exp.Expr, key: str) -> str:
    return str(join.args.get(key) or "").upper()


def _sql(name: str) -> str:
    """The name as it must be written in SQL, quoted only if it has to be."""
    try:
        tokens = DuckDB().tokenize(name)
    except SqlglotError:
        tokens = []
    plain = len(tokens) == 1 and tokens[0].token_type is TokenType.VAR and tokens[0].text == name
    return name if plain else quote(name)


def _selects(reference: _Reference) -> list[exp.Expr]:
    select = reference.scope.expression
    return list(select.selects) if isinstance(select, exp.Select) else []


def _carried(select: exp.Expr, alias: str, name: str, line: int) -> str:
    """The output name under which ``alias.name`` is passed on unchanged."""
    for item in select.selects if isinstance(select, exp.Select) else []:
        if item.is_star:
            star = item.this if isinstance(item, exp.Column) else item
            table = item.table.casefold() if isinstance(item, exp.Column) else ""
            if table in {"", alias} and not any(star.args.get(key) for key in _STAR_CHANGES):
                return name
            continue
        column = item.unalias()
        if (
            isinstance(column, exp.Column)
            and column.name.casefold() == name
            and column.table.casefold() in {"", alias}
        ):
            return str(item.alias_or_name.casefold())
    raise _NotAnalyzed(
        f"the SELECT on line {line} does not return the example ID '{name}' as a plain column, so "
        "it may combine rows from several examples"
    )


def _short(node: exp.Expr) -> str:
    text = node.sql(dialect="duckdb", comments=False)
    return text if len(text) <= 60 else text[:57] + "..."


def _events(source: Source) -> frozenset[str]:
    """Event-time columns that are not the clock itself."""
    if source.event_time is None or source.event_time.casefold() == source.clock.casefold():
        return frozenset()
    return frozenset({source.event_time.casefold()})


def _decorated(node: exp.Expr) -> bool:
    """A table with nested joins, sampling, pivots or a column list."""
    alias = node.args.get("alias")
    extras = ("joins", "laterals", "pivots", "sample", "ordinality", "when", "version")
    return (
        not isinstance(node, exp.Table)
        or any(node.args.get(key) for key in extras)
        or (alias is not None and bool(alias.args.get("columns")))
        or isinstance(node.parent, exp.TableSample)
    )


def _why_not_joined(scope: Scope) -> str:
    if scope.is_subquery:
        return "it is read in a subquery"
    if scope.is_derived_table or scope.is_udtf:
        return "it is read in a subquery in FROM"
    return "the query does not start FROM the examples table"


def _projection(inner: _Reference) -> dict[str, str]:
    """Output name to base column, for a CTE that only selects and renames. ``*`` alone is kept."""
    select = inner.scope.expression
    plain = {"expressions", "from_", "from", "kind", "with_", "with"}
    extra = [key for key, value in select.args.items() if value and key not in plain]
    if not isinstance(select, exp.Select) or extra or _decorated(inner.node):
        raise _NotAnalyzed("its CTE does more than select and rename columns")
    if select.args.get("with_") or select.args.get("with"):
        raise _NotAnalyzed("it is more than one CTE deep")
    cte = select.parent
    if cte is not None and cte.args.get("alias") and cte.args["alias"].args.get("columns"):
        raise _NotAnalyzed("a column list after a CTE name is not supported")
    outputs: dict[str, str] = {}
    for item in select.selects:
        if item.is_star:
            star = item.this if isinstance(item, exp.Column) else item
            if len(select.selects) > 1 or any(star.args.get(key) for key in _STAR_CHANGES):
                raise _NotAnalyzed("its CTE combines * with other columns")
            return {"*": "*"}
        column = item.unalias()
        if not isinstance(column, exp.Column) or column.args.get("db"):
            raise _NotAnalyzed("its CTE does more than select and rename columns")
        if column.table and column.table.casefold() != inner.alias:
            raise _NotAnalyzed("its CTE does more than select and rename columns")
        output = item.alias_or_name.casefold()
        if output in outputs:
            raise _NotAnalyzed(f"its CTE selects '{output}' twice")
        outputs[output] = column.name.casefold()
    return outputs


def _conjuncts(condition: exp.Expr | None) -> list[exp.Expr]:
    """The positive, top-level parts of an AND list. NOT and OR stay whole."""
    found: list[exp.Expr] = []
    stack = [condition] if condition is not None else []
    while stack:
        node = stack.pop()
        node = _bare(node)
        if isinstance(node, exp.And):
            stack += [node.expression, node.this]
        else:
            found.append(node)
    return found


def _bare(node: exp.Expr) -> exp.Expr:
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _is_column(node: exp.Expr, alias: str, names: frozenset[str]) -> bool:
    node = _bare(node)
    return (
        isinstance(node, exp.Column)
        and not node.args.get("db")
        and node.table.casefold() == alias
        and node.name.casefold() in names
    )


def _is_plain(condition: exp.Expr, times: frozenset[str]) -> bool:
    """A condition that clearly is not a time bound: a key match or a filter on a value."""
    if condition.find(exp.Query, *_EITHER) is not None:
        return False
    if any(not isinstance(_bare(n.this), exp.Is) for n in condition.find_all(exp.Not)):
        return False  # only IS NOT NULL; other negations could switch the join off
    if any(not value.this for value in condition.find_all(exp.Boolean)):
        return False
    columns = list(condition.find_all(exp.Column))
    if any(column.name.casefold() in times for column in columns):
        return False
    for comparison in condition.find_all(*_COMPARISONS):
        for side in comparison.iter_expressions():
            if len({column.table.casefold() for column in side.find_all(exp.Column)}) > 1:
                return False  # such as date_diff('day', p.arrived, e.day) >= 0
    for comparison in condition.find_all(*_INEQUALITIES):
        sides = [_bare(side) for side in comparison.iter_expressions()]
        numbers = [side for side in sides if _is_number(side)]
        if len(numbers) < len(sides) - 1:
            return False
    return True


def _is_number(node: exp.Expr) -> bool:
    if isinstance(node, exp.Neg):
        node = _bare(node.this)
    return isinstance(node, exp.Literal) and not node.is_string
