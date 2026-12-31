"""Static rules for untimed joins, windows and precomputed aggregates.

Each use of a time-based source gets one verdict about that join only. The rule claims
something only for shapes it fully understands; everything else is NOT ANALYZED.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass, replace

import duckdb
import sqlglot
from sqlglot import exp
from sqlglot.dialects.duckdb import DuckDB
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, ScopeType, traverse_scope
from sqlglot.tokenizer_core import TokenType

from .config import Config, Source, TableName
from .guard import inspect_query
from .models import CheckResult, CheckVerdict, JoinResult, LeakcheckError
from .sandbox import quote
from .source import SourceText
from .window_rule import covers_whole_partition, window_reaches_future

logging.getLogger("sqlglot").setLevel(logging.CRITICAL)

_INEQUALITIES = (exp.LT, exp.LTE, exp.GT, exp.GTE, exp.Between)
_COMPARISONS = (*_INEQUALITIES, exp.EQ, exp.NEQ, exp.NullSafeEQ, exp.NullSafeNEQ)
_EITHER = (exp.Or, exp.Xor)
_CLAUSES = (exp.Select, exp.Group, exp.Order, exp.Where, exp.Having, exp.And, exp.Tuple)
_STAR_CHANGES = ("except", "except_", "replace", "rename")
_INTERVAL_UNITS = frozenset(
    {"YEAR", "MONTH", "WEEK", "DAY", "HOUR", "MINUTE", "SECOND", "MILLISECOND", "MICROSECOND"}
)
_TRUNC_UNITS = frozenset({"YEAR", "QUARTER", "MONTH", "WEEK", "DAY", "HOUR", "MINUTE", "SECOND"})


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
    lineage: tuple[_Reference, ...] = ()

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
        self._ids = tuple(key.casefold() for key in config.examples.id)
        self._example_scopes = {
            r.scope
            for r in self._references
            if isinstance(r.source, exp.Table) and _key(r.source) == config.examples.name.key
        }
        self._union = self._top_level_union()
        self._features = self._feature_joins()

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
        waivers = self._text.waivers()
        ordered = sorted(results, key=lambda result: (result.line, result.column, result.alias))
        # An on-line waiver takes precedence over one on the previous line. A waiver is used once.
        for index, result in enumerate(ordered):
            if not result.verdict.is_leak:
                continue
            waiver = next(
                (
                    candidate
                    for line in (result.line, result.line - 1)
                    for candidate in waivers
                    if candidate.rule is result.verdict
                    and candidate.line == line
                    and candidate.reason
                ),
                None,
            )
            if waiver is not None:
                ordered[index] = replace(result, waiver=waiver)
                waivers.remove(waiver)
        return CheckResult(ordered, waivers)

    def _table(self, table: exp.Table, name: str) -> Iterator[JoinResult]:
        """One verdict per join that reads this table, directly or through a CTE."""
        source = self._config.sources[name]
        reference = next((r for r in self._references if r.node is table), None)
        try:
            if reference is None:
                raise _NotAnalyzed("this use of the table is not supported")
            if window := self._point_window(reference, name, source, table):
                yield window
                return
            self._refuse_query_shape()
            if reference.scope.is_subquery:
                yield self._scalar(reference, name, source, table)
                return
            joined = self._direct(reference, name, source, table)
        except _NotAnalyzed as why:
            yield self._result(CheckVerdict.NOT_ANALYZED, name, table, table, str(why))
            return
        if joined is not None:
            yield self._join(joined)
            return
        try:
            if windows := self._source_windows(reference, name, source, table):
                yield from windows
                return
            if aggregate := self._preaggregate(reference, name, source, table):
                yield from aggregate
                return
            uses = self._through_cte(reference, name, source, table)
        except _NotAnalyzed as why:
            yield self._result(CheckVerdict.NOT_ANALYZED, name, table, table, str(why))
            return
        for use in uses:
            yield self._join(use)

    # Query-wide guards

    def _refuse_query_shape(self) -> None:
        if not self._example_scopes:
            raise _NotAnalyzed("the query does not read the examples table")
        uses = sum(
            isinstance(r.source, exp.Table) and _key(r.source) == self._config.examples.name.key
            for r in self._references
        )
        if uses > 1 and (uses != len(self._example_scopes) or not (self._union or self._features)):
            raise _NotAnalyzed("the query uses the examples table more than once")
        if not self._union and (union := self._tree.find(exp.SetOperation)) is not None:
            raise _NotAnalyzed(f"set operations are not supported (line {self._line(union)})")
        for where in self._tree.find_all(exp.Where):
            if (either := where.find(*_EITHER)) is not None:
                raise _NotAnalyzed(f"a WHERE clause contains OR (line {self._line(either)})")

    def _top_level_union(self) -> bool:
        if not isinstance(self._tree, exp.Union):
            return False
        if any(
            operation.args.get("distinct") is not False
            or not _only(operation, {"this", "expression", "distinct"})
            for operation in self._tree.find_all(exp.SetOperation)
        ):
            return False
        leaves = {
            scope.expression: scope
            for scope in self._scopes
            if isinstance(scope.expression, exp.Select)
        }
        if (
            len(leaves)
            != len(self._scopes)
            - sum(isinstance(scope.expression, exp.Union) for scope in self._scopes)
            or set(leaves.values()) != self._example_scopes
        ):
            return False
        if any(
            scope.scope_type is not ScopeType.SET_OPERATION or self._reads_examples(scope) is None
            for scope in leaves.values()
        ):
            return False
        # Every branch must put the IDs in the same output positions.
        positions: set[tuple[int, ...]] = set()
        for scope in leaves.values():
            select = scope.expression
            assert isinstance(select, exp.Select)
            alias = self._reads_examples(scope)
            column_positions = {
                column.name.casefold(): index
                for index, item in enumerate(select.selects)
                if isinstance(column := item.unalias(), exp.Column)
                and not item.is_star
                and column.table.casefold() in {"", alias}
            }
            if any(name not in column_positions for name in self._ids):
                return False
            positions.add(tuple(column_positions[name] for name in self._ids))
        return len(positions) == 1

    def _feature_joins(self) -> dict[Scope, tuple[str, tuple[str, ...]]]:
        """Feature CTEs, each one row set per example, that the final SELECT joins by example ID.

        The final SELECT may start from the examples table or from one of the features.
        """
        root = next(scope for scope in self._scopes if scope.is_root)
        features = self._example_scopes - {root}
        if (
            len(self._example_scopes) < 2
            or any(not scope.is_cte for scope in features)
            or not isinstance(root.expression, exp.Select)
        ):
            return {}
        refs = [ref for ref in self._references if ref.scope is root and ref.source in features]
        others = [ref for ref in self._references if ref.scope is root and ref not in refs]
        if len(refs) != len(features) or {ref.source for ref in refs} != features:
            return {}
        from_examples = self._reads_examples(root) if root in self._example_scopes else None
        if len(others) != (from_examples is not None):
            return {}
        start = root.expression.args.get("from_")
        left = next((ref for ref in refs if start and ref.node is start.this), None)
        if left is None and from_examples is None:
            return {}
        keys: dict[Scope, tuple[str, tuple[str, ...]]] = {}
        try:
            for ref in refs:
                if (
                    not isinstance(ref.source, Scope)
                    or (alias := self._reads_examples(ref.source)) is None
                ):
                    return {}
                keys[ref.source] = (
                    ref.alias,
                    tuple(
                        _carried(
                            ref.source.expression, alias, name, self._line(ref.source.expression)
                        )
                        for name in self._ids
                    ),
                )
        except _NotAnalyzed:
            return {}
        if left is None:
            assert from_examples is not None
            left_alias, left_ids = from_examples, self._ids
        else:
            assert isinstance(left.source, Scope)
            left_alias, left_ids = keys[left.source]
        known = [(left_alias, left_ids)]  # tables already tied to the same example
        order = [join.this for join in root.expression.args.get("joins") or []]
        for ref in sorted(
            (ref for ref in refs if ref is not left), key=lambda r: order.index(r.node)
        ):
            assert isinstance(ref.source, Scope)
            right_alias, right_ids = keys[ref.source]
            join = ref.node.parent
            if (
                not isinstance(join, exp.Join)
                or _word(join, "side") not in {"", "LEFT"}
                or _word(join, "method")
                or _word(join, "kind") not in {"", "INNER", "OUTER"}
            ):
                return {}
            using = {item.name.casefold() for item in join.args.get("using") or []}
            conditions = _conjuncts(join.args.get("on"))
            if not all(
                (a == b and a in using)
                or any(
                    _column_equality(condition, alias, ids[index], right_alias, b)
                    for condition in conditions
                    for alias, ids in known
                )
                for index, (a, b) in enumerate(zip(left_ids, right_ids, strict=True))
            ):
                return {}
            known.append((right_alias, right_ids))
        return dict.fromkeys(keys, (left_alias, left_ids))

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
        return _Joined(name, source, reference, table, clock, _events(source), source.clock)

    def _through_cte(
        self,
        inner: _Reference,
        name: str,
        source: Source,
        table: exp.Table,
        lineage: tuple[_Reference, ...] = (),
        clocks: frozenset[str] | None = None,
        events: frozenset[str] | None = None,
        shown: str | None = None,
        *,
        allow_windows: bool = False,
    ) -> list[_Joined]:
        if inner in lineage:
            raise _NotAnalyzed("recursive CTE lineage is not supported")
        if clocks is None:
            clocks, events, shown = (
                frozenset({source.clock.casefold()}),
                _events(source),
                source.clock,
            )
        assert events is not None
        assert shown is not None
        outputs = _projection(inner, allow_windows=allow_windows)
        if "*" not in outputs:
            clocks = frozenset(out for out, base in outputs.items() if base in clocks)
            events = frozenset(out for out, base in outputs.items() if base in events)
            written = {
                item.alias_or_name.casefold(): item.alias_or_name for item in _selects(inner)
            }
            shown = written[min(clocks)] if clocks else source.clock
        uses = self._uses(inner.scope)
        if not uses:
            raise _NotAnalyzed("this CTE is never used")
        chain = (*lineage, inner)
        found = []
        for use in uses:
            if use.scope.is_cte and self._reads_examples(use.scope) is None:
                try:
                    found.extend(
                        self._through_cte(use, name, source, table, chain, clocks, events, shown)
                    )
                    continue
                except _NotAnalyzed:
                    if len(uses) == 1:
                        raise
            found.append(_Joined(name, source, use, table, clocks, events, shown, chain))
        return found

    def _uses(self, scope: Scope) -> list[_Reference]:
        return [
            reference
            for reference in self._references
            if isinstance(reference.source, Scope) and reference.source is scope
        ]

    def _source_windows(
        self, reference: _Reference, name: str, source: Source, table: exp.Table
    ) -> list[JoinResult]:
        if not reference.scope.is_cte:
            return []
        selected = _selects(reference)
        windows = {
            item.alias_or_name.casefold(): found
            for item in selected
            if (found := list(item.find_all(exp.Window)))
        }
        if not windows:
            return []

        clock = frozenset({source.clock.casefold()})
        by_output: dict[str, bool | None] = {}
        for output, found in windows.items():
            reaches = [self._looks_ahead(window, reference, clock, source) for window in found]
            by_output[output] = True if True in reaches else None if None in reaches else False

        results = []
        for use in self._through_cte(reference, name, source, table, allow_windows=True):
            verdict = self._join(use)
            if verdict.verdict is CheckVerdict.NO_FINDING:
                columns, starred = _names_read(use.reference)
                read = [output for output in windows if starred or output in columns]
                used = [o for o in read if self._reaches_result(use.reference, frozenset({o}))]
                future = next((output for output in used if by_output[output]), None)
                if (
                    len(use.lineage) != 1
                    or not used
                    or any(by_output[output] is None for output in read)
                    or (future is None and any(by_output[output] for output in read))
                ):
                    verdict = replace(
                        verdict,
                        verdict=CheckVerdict.NOT_ANALYZED,
                        message="the source window's order, frame or output could not be traced",
                        note=None,
                    )
                elif future is not None:
                    verdict = replace(
                        verdict,
                        verdict=CheckVerdict.LEAK002,
                        message=(
                            f"the source window on line {self._line(windows[future][0])} can read "
                            "later-known rows before the join applies the cutoff. "
                            "Apply the window after bounding arrivals for each example"
                        ),
                        note=None,
                    )
            results.append(verdict)
        return results

    def _reaches_result(self, reference: _Reference, names: frozenset[str]) -> bool:
        """Whether these columns can affect the final result, and are not just dropped later."""
        columns, starred = _names_read(reference)
        if not starred and not names & columns:
            return False
        scope = reference.scope
        if scope.is_root:
            return True
        in_list = {id(c) for item in _selects(reference) for c in item.find_all(exp.Column)}
        if any(
            id(column) not in in_list
            and column.name.casefold() in names
            and column.table.casefold() in {"", reference.alias}
            for column in scope.columns
        ):
            return True  # it filters, groups or orders rows
        passed = {
            item.alias_or_name.casefold()
            for item in _selects(reference)
            if any(column.name.casefold() in names for column in item.find_all(exp.Column))
        }
        onward = frozenset(passed | (names if starred else set()))
        return any(self._reaches_result(use, onward) for use in self._uses(scope))

    def _looks_ahead(
        self, window: exp.Window, reference: _Reference, clock: frozenset[str], source: Source
    ) -> bool | None:
        """Whether a window over raw rows can read rows that arrived after the current one."""
        order = window.args.get("order")
        if not order:
            return covers_whole_partition(window) or None
        first = order.expressions[0]
        if not _plain_column(first.this, reference.alias, clock | _events(source)):
            return None
        return window_reaches_future(
            window,
            descending=bool(first.args.get("desc")),
            event_time=_plain_column(first.this, reference.alias, _events(source)),
        )

    def _point_window(
        self, reference: _Reference, name: str, source: Source, table: exp.Table
    ) -> JoinResult | None:
        """Recognize a window over raw timed rows and example markers, joined by UNION ALL."""
        scope = reference.scope
        union_scope = scope.parent
        if union_scope is None or scope.scope_type is not ScopeType.SET_OPERATION:
            return None
        union = union_scope.expression
        if (
            not isinstance(union, exp.Union)
            or not union_scope.is_cte
            or union.args.get("distinct") is not False
            or not _only(union, {"this", "expression", "distinct"})
            or len(self._example_scopes) != 1
        ):
            return None
        [examples] = self._example_scopes
        examples_alias = self._reads_examples(examples)
        raw, prediction = scope.expression, examples.expression
        if (
            examples_alias is None
            or union.this is not raw
            or union.expression is not prediction
            or not _only(raw, {"expressions", "from_"})
            or not _only(prediction, {"expressions", "from_"})
            or raw.args["from_"].this is not table
            or _decorated(table)
            or len(raw.selects) != len(prediction.selects)
            or any(item.is_star for item in raw.selects)
            or any(
                item.find(exp.Window, exp.AggFunc, exp.Query, exp.UDTF) is not None
                for item in (*raw.selects, *prediction.selects)
            )
        ):
            return None
        uses = self._uses(union_scope)
        if len(uses) != 1:
            return None
        [use] = uses
        window_select = use.scope.expression
        outer_uses = self._uses(use.scope)
        if (
            not use.scope.is_cte
            or len(outer_uses) != 1
            or not isinstance(window_select, exp.Select)
            or not _only(window_select, {"expressions", "from_"})
            or window_select.args["from_"].this is not use.node
            or len(window_select.selects) != 2
            or not window_select.selects[0].is_star
            or window_select.selects[0].sql(comments=False) != "*"
        ):
            return None
        feature = window_select.selects[1]
        window = feature.unalias()
        if not isinstance(feature, exp.Alias) or not isinstance(window, exp.Window):
            return None
        [output] = outer_uses
        top = output.scope.expression
        if (
            not output.scope.is_root
            or not isinstance(top, exp.Select)
            or not _only(top, {"expressions", "from_", "where", "with_"})
            or top.args["from_"].this is not output.node
        ):
            return None
        names = [item.alias_or_name.casefold() for item in raw.selects]
        if not all(names) or len(names) != len(set(names)) or feature.alias.casefold() in names:
            return None
        if any(
            alias.args.get("columns")
            for node in (union.parent, window_select.parent)
            if node is not None and (alias := node.args.get("alias"))
        ):
            return None

        def pair(column: exp.Expr, alias: str) -> tuple[exp.Expr, exp.Expr] | None:
            if not isinstance(column, exp.Column) or column.table.casefold() not in {"", alias}:
                return None
            if column.name.casefold() not in names:
                return None
            index = names.index(column.name.casefold())
            return raw.selects[index].unalias(), prediction.selects[index].unalias()

        where = top.args.get("where")
        marker = pair(_bare(where.this), output.alias) if where else None
        if not (
            marker
            and isinstance(marker[0], exp.Boolean)
            and marker[0].this is False
            and isinstance(marker[1], exp.Boolean)
            and marker[1].this is True
        ):
            return None
        seen_ids: set[str] = set()
        features = 0
        for item in top.selects:
            column = item.unalias()
            if isinstance(column, exp.Column) and column.table.casefold() in {"", output.alias}:
                if column.name.casefold() == feature.alias.casefold():
                    features += 1
                    continue
                if (
                    (mapped := pair(column, output.alias))
                    and item.alias_or_name.casefold() in self._ids
                    and _plain_column(mapped[1], examples_alias, {item.alias_or_name.casefold()})
                ):
                    seen_ids.add(item.alias_or_name.casefold())
                    continue
            return None
        if features != 1 or seen_ids != set(self._ids):
            return None

        order = window.args.get("order")
        if not order or len(order.expressions) != 1:
            return None
        sort = order.expressions[0]
        ordered = pair(sort.this, use.alias)
        if not ordered or not _plain_column(ordered[1], examples_alias, {self._cutoff}):
            return None
        by_arrival = _plain_column(ordered[0], reference.alias, {source.clock.casefold()})
        by_event = _plain_column(ordered[0], reference.alias, _events(source))
        if not (by_arrival or by_event):
            return None
        for partition in window.args.get("partition_by") or []:
            mapped = pair(partition, use.alias)
            if not mapped or not all(isinstance(side, exp.Column) for side in mapped):
                return None

        reaches = window_reaches_future(
            window, descending=bool(sort.args.get("desc")), event_time=by_event
        )
        if reaches is None:
            verdict = CheckVerdict.NOT_ANALYZED
            message = "the window offset or frame could not be resolved"
        elif reaches:
            verdict = CheckVerdict.LEAK002
            if by_event:
                message = (
                    "the window sorts on event time, so an earlier event may arrive "
                    "after the cutoff"
                )
            else:
                message = "the window can read rows that arrived after the example cutoff"
            message += ". Bound arrivals before applying the window"
        else:
            verdict = CheckVerdict.NO_FINDING
            message = "the window uses only rows knowable at the example cutoff"
        return self._result(verdict, name, window, table, message)

    def _scalar(
        self, reference: _Reference, name: str, source: Source, table: exp.Table
    ) -> JoinResult:
        scope = reference.scope
        select = scope.expression
        outer = scope.parent
        holder = select.parent
        examples = self._reads_examples(outer) if outer is not None else None
        if (
            examples is None
            or outer is None
            or not isinstance(outer.expression, exp.Select)
            or not isinstance(holder, exp.Subquery)
        ):
            raise _NotAnalyzed("it is read in a subquery outside the SELECT list")
        start = select.args.get("from_")
        if (
            not isinstance(select, exp.Select)
            or not _in_select_list(holder, outer.expression)
            or start is None
            or start.this is not table
            or _decorated(table)
            or not _only(select, {"expressions", "from_", "where", "order", "limit"})
            or len(select.selects) != 1
        ):
            raise _NotAnalyzed("it is read in a subquery with an unsupported shape")

        alias = reference.alias
        clock_names = frozenset({source.clock.casefold()})
        events = _events(source)

        # An unqualified name belongs to the subquery's own table if that table has it.
        def is_clock(node: exp.Expr) -> bool:
            return _plain_column(_bare(node), alias, clock_names)

        def is_event(node: exp.Expr) -> bool:
            return _plain_column(_bare(node), alias, events)

        def is_cutoff(node: exp.Expr) -> bool:
            return _is_column(node, examples, frozenset({self._cutoff}))

        where = select.args.get("where")
        predicates = _conjuncts(where.this if where else None)
        bounds = [_time_bound(predicate, is_clock, is_cutoff) for predicate in predicates]
        bounded = CheckVerdict.NO_FINDING in bounds
        if not bounded:
            self._refuse_unclear_scalar(select, holder, alias, clock_names | events)
            for predicate, bound in zip(predicates, bounds, strict=True):
                if not (
                    bound is CheckVerdict.LEAK001
                    or _event_bound(predicate, is_event, is_cutoff)
                    or _window_start(predicate, lambda v: is_clock(v) or is_event(v), is_cutoff)
                    or _is_plain(predicate, clock_names | events | {self._cutoff})
                ):
                    raise _NotAnalyzed(
                        "the subquery uses an arrival filter the checker cannot trace"
                    )
        joined = _Joined(name, source, reference, table, clock_names, _events(source), source.clock)
        if bounded:
            self._refuse_mixed_examples(outer, examples)
            return self._result(
                CheckVerdict.NO_FINDING,
                name,
                table,
                table,
                f"the scalar subquery limits {joined.clock} to the example cutoff "
                "before selecting a value",
                joined,
            )
        return self._result(
            CheckVerdict.LEAK001,
            name,
            table,
            table,
            f"the scalar subquery can read later-known rows. Add {joined.clock} <= "
            f"{_sql(examples)}.{_sql(self._config.examples.cutoff)} to its WHERE clause",
            joined,
        )

    def _refuse_unclear_scalar(
        self, select: exp.Select, holder: exp.Expr, alias: str, times: frozenset[str]
    ) -> None:
        """Before calling a subquery a leak, be sure that a later row would change its value."""
        value = select.selects[0].unalias()
        order, limit = select.args.get("order"), select.args.get("limit")
        columns = list(value.find_all(exp.Column))
        conditional = (exp.Case, exp.If, exp.Filter, exp.Window, exp.Query)
        if value.find(*conditional) or any(
            column.name.casefold() == self._cutoff for column in columns
        ):
            raise _NotAnalyzed("it is read in a subquery with an unsupported value")
        if value.find(exp.AggFunc):
            if order or limit:
                raise _NotAnalyzed("it is read in a subquery with an unsupported aggregate")
        elif (
            not isinstance(value, exp.Column)
            or value.table.casefold() not in {"", alias}
            or not order
            or not _plain_column(_bare(order.expressions[0].this), alias, times)
            or not limit
            or not _integer(limit.expression, 1)
        ):
            raise _NotAnalyzed("it is read in a subquery whose selected rows are not clear")
        step = holder.parent
        while step is not None and not isinstance(step, exp.Select):
            if isinstance(step, conditional):
                raise _NotAnalyzed("it is read in a subquery inside a condition")
            step = step.parent

    def _preaggregate(
        self, reference: _Reference, name: str, source: Source, table: exp.Table
    ) -> list[JoinResult]:
        select = reference.scope.expression
        group = select.args.get("group")
        start = select.args.get("from_")
        if (
            not reference.scope.is_cte
            or not isinstance(select, exp.Select)
            or not group
            or start is None
            or start.this is not table
            or _decorated(table)
            or not _only(select, {"expressions", "from_", "where", "group"})
            or not _only(group, {"expressions", "all"})
        ):
            return []
        times = frozenset({source.clock.casefold()}) | _events(source)
        where = select.args.get("where")
        if not all(_is_plain(part, times) for part in _conjuncts(where.this if where else None)):
            return []
        grouped = group.expressions
        if group.args.get("all"):  # GROUP BY ALL takes every output without an aggregate
            grouped = [
                value for item in select.selects if not (value := item.unalias()).find(exp.AggFunc)
            ]
        fields = {
            column.name.casefold()
            for column in grouped
            if isinstance(column, exp.Column) and column.table.casefold() in {"", reference.alias}
        }
        if not fields or len(fields) != len(grouped):
            return []
        keys, measurements, latest = set(), set(), set()
        for output in select.selects:
            value, alias = output.unalias(), output.alias_or_name.casefold()
            if (
                isinstance(value, exp.Column)
                and value.name.casefold() in fields
                and value.table.casefold() in {"", reference.alias}
            ):
                keys.add(alias)
            elif (
                isinstance(value, exp.Max)
                and isinstance(clock := value.this, exp.Column)
                and clock.name.casefold() == source.clock.casefold()
                and clock.table.casefold() in {"", reference.alias}
            ):
                latest.add(alias)
            elif isinstance(value, exp.AggFunc) and not value.find(exp.Case, exp.If, exp.Query):
                measurements.add(alias)
            else:
                return []
        uses = self._uses(reference.scope)
        if len(uses) != 1 or not measurements:
            return []
        [use] = uses
        outer = use.scope.expression
        examples = self._reads_examples(use.scope)
        join = use.node.parent
        if (
            examples is None
            or not use.scope.is_root
            or not isinstance(outer, exp.Select)
            or not isinstance(join, exp.Join)
            or len(outer.args.get("joins") or []) != 1
            or _word(join, "side") not in {"", "LEFT"}
            or _word(join, "method")
            or _word(join, "kind") not in {"", "INNER", "OUTER"}
            or not _only(outer, {"expressions", "from_", "joins", "with_"})
            or not any(
                _plain_column(column, use.alias, measurements)
                for item in outer.selects
                if item.find(exp.Case, exp.If, exp.Query) is None
                for column in item.find_all(exp.Column)
            )
        ):
            return []
        using = {key.name.casefold() for key in join.args.get("using") or []}
        if using - keys:
            return []
        for condition in _conjuncts(join.args.get("on")):
            comparison = _upper_bound(condition)
            if comparison and (
                _is_column(comparison[0], use.alias, frozenset(latest))
                and _is_column(comparison[1], examples, frozenset({self._cutoff}))
            ):
                continue
            if not isinstance(condition, exp.EQ) or not any(
                isinstance(left, exp.Column)
                and left.table.casefold() == examples
                and _is_column(right, use.alias, frozenset(keys))
                for left, right in (
                    (condition.this, condition.expression),
                    (condition.expression, condition.this),
                )
            ):
                return []
        if not (join.args.get("on") or using) or self._local_windows(use.scope):
            return []
        self._refuse_mixed_examples(use.scope, examples)
        return [
            self._result(
                CheckVerdict.LEAK003,
                name,
                use.node,
                table,
                f"{name} is aggregated on line {self._line(select)} before an example cutoff "
                "is applied. "
                "Join and bound the input rows for each example before aggregating",
            )
        ]

    # Judging one join

    def _join(self, joined: _Joined) -> JoinResult:
        node = joined.reference.node
        try:
            if joined.lineage:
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
        if join is None or _decorated(node) or _word(join, "method") not in {"", "ASOF"}:
            raise _NotAnalyzed("this kind of join is not supported")
        if _word(join, "kind") not in {"", "INNER", "OUTER"}:
            raise _NotAnalyzed(f"a {_word(join, 'kind')} JOIN is not supported")
        examples = str(self._reads_examples(scope))

        def is_cutoff(value: exp.Expr) -> bool:
            return _is_column(value, examples, frozenset({self._cutoff}))

        def is_clock(value: exp.Expr) -> bool:
            return _is_column(value, joined.alias, joined.clocks)

        def is_event(value: exp.Expr) -> bool:
            return _is_column(value, joined.alias, joined.events)

        def event_bound(condition: exp.Expr) -> bool:
            return _event_bound(condition, is_event, is_cutoff)

        def starts(condition: exp.Expr) -> bool:
            return _window_start(condition, lambda v: is_clock(v) or is_event(v), is_cutoff)

        on = _conjuncts(join.args.get("on"))
        where = _conjuncts(where_node.this if (where_node := select.args.get("where")) else None)
        on_bounds = [_time_bound(condition, is_clock, is_cutoff) for condition in on]
        if _word(join, "method") == "ASOF":
            inequalities = [
                (i, upper) for i, term in enumerate(on) if (upper := _upper_bound(term))
            ]
            if len(inequalities) != 1:
                raise _NotAnalyzed("ASOF needs one explicit comparison on the configured times")
            index, (early, late, _) = inequalities[0]
            if is_cutoff(early) and _is_column(late, joined.alias, joined.clocks | joined.events):
                on_bounds[index] = CheckVerdict.LEAK001
            elif not ((is_clock(early) and is_cutoff(late)) or event_bound(on[index])):
                raise _NotAnalyzed("the ASOF comparison does not use the configured times")
        where_bounds = [_time_bound(condition, is_clock, is_cutoff) for condition in where]
        in_on = CheckVerdict.NO_FINDING in on_bounds
        in_where = CheckVerdict.NO_FINDING in where_bounds
        if in_where and not in_on and _word(join, "method") == "ASOF":
            if CheckVerdict.LEAK001 in on_bounds:
                raise _NotAnalyzed("the ASOF condition and WHERE limit arrivals in opposite ways")
            return self._result(
                CheckVerdict.LEAK001,
                joined.name,
                node,
                joined.table,
                f"WHERE runs after ASOF has picked a row from {joined.name}, so a later-known row "
                f"can still replace the right one. {self._asof_fix(joined)}",
                joined,
            )
        if in_on or in_where:
            self._refuse_mixed_examples(scope, examples)
            note = None
            if _word(join, "side") == "LEFT" and not in_on:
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
        future_bound = None
        allowed: set[int] = set()
        for condition, bound in zip(on, on_bounds, strict=True):
            if bound is CheckVerdict.LEAK001:
                future_bound = condition
            elif event_bound(condition):
                by_event = True
            elif not starts(condition) and not _is_plain(condition, times):
                raise _NotAnalyzed(
                    f"this join condition is not supported: {_short(condition)} "
                    f"(line {self._line(condition)})"
                )
            allowed |= {id(column) for column in condition.find_all(exp.Column)}
        for condition, bound in zip(where, where_bounds, strict=True):
            if bound is CheckVerdict.LEAK001:
                future_bound = condition
            elif event_bound(condition):
                by_event = True
            elif not starts(condition):
                continue
            allowed |= {id(column) for column in condition.find_all(exp.Column)}
        if self._local_windows(scope):
            if latest := self._latest_unbounded(scope, examples, joined):
                window_columns = {id(column) for column in latest.find_all(exp.Column)}
                self._refuse_bound_elsewhere(joined, join, allowed | window_columns)
                return self._result(
                    CheckVerdict.LEAK002,
                    joined.name,
                    node,
                    joined.table,
                    f"row_number can choose a later-known row (line {self._line(latest)}); "
                    "bound arrivals before ranking the rows",
                    joined,
                )
            raise _NotAnalyzed("a window may bound which joined rows are used")
        self._refuse_bound_elsewhere(joined, join, allowed)
        return self._leak(joined, by_event, future_bound)

    def _refuse_mixed_examples(self, scope: Scope, alias: str) -> None:
        """A bounded row is safe only for its own example, so rows must not reach other examples.

        Follow the joined rows to the final SELECT. While every step passes the example's ID on as
        a plain column, SQL itself guarantees that no step grouped several examples together.
        """
        names = list(self._ids)
        while True:
            select = scope.expression
            line = self._line(select)
            for window in self._local_windows(scope):
                partition = window.args.get("partition_by") or []
                if not all(_has_key(partition, {alias, ""}, name) for name in names):
                    raise _NotAnalyzed(f"a window on line {self._line(window)} can mix examples")
            if select.args.get("limit") or select.args.get("offset"):
                raise _NotAnalyzed(f"LIMIT can choose between examples (line {line})")
            group = select.args.get("group")
            if group is not None and group.find(exp.GroupingSets, exp.Rollup, exp.Cube):
                raise _NotAnalyzed(f"grouping sets can combine examples (line {line})")
            carried = [_carried(select, alias, name, line) for name in names]
            distinct = select.args.get("distinct")
            if distinct is not None and (on := distinct.args.get("on")) is not None:
                keys = on.expressions if isinstance(on, exp.Tuple) else [on]
                if not all(
                    _has_key(keys, {alias}, name) or _has_key(keys, {""}, output)
                    for name, output in zip(names, carried, strict=True)
                ):
                    raise _NotAnalyzed(f"DISTINCT ON can choose between examples (line {line})")
            names = carried
            if scope.is_root or (self._union and scope.scope_type is ScopeType.SET_OPERATION):
                return
            uses = self._uses(scope)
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
            if scope in self._features:
                alias, names_tuple = self._features[scope]
                names = list(names_tuple)
            else:
                alias = use.alias
            scope = use.scope

    def _local_windows(self, scope: Scope) -> list[exp.Window]:
        return list(scope.find_all(exp.Window))

    def _latest_unbounded(self, scope: Scope, examples: str, joined: _Joined) -> exp.Window | None:
        qualify = scope.expression.args.get("qualify")
        predicate = _bare(qualify.this) if qualify else None
        if not isinstance(predicate, exp.EQ):
            return None
        window, limit = _bare(predicate.this), _bare(predicate.expression)
        if not isinstance(window, exp.Window) or not isinstance(window.this, exp.RowNumber):
            return None
        if not isinstance(limit, exp.Literal) or limit.is_string or limit.name != "1":
            return None
        order = window.args.get("order")
        sort = order.expressions if order else []
        partitions = window.args.get("partition_by") or []
        if len(sort) != 1 or not sort[0].args.get("desc"):
            return None
        if not _is_column(sort[0].this, joined.alias, joined.clocks | joined.events):
            return None
        if not all(
            any(_is_column(item, examples, frozenset({name})) for item in partitions)
            for name in self._ids
        ):
            return None
        return window

    def _written_cutoff(self, joined: _Joined) -> str:
        start = joined.reference.scope.expression.args
        written = (start.get("from_") or start["from"]).this.alias_or_name
        return f"{_sql(written)}.{_sql(self._config.examples.cutoff)}"

    def _asof_fix(self, joined: _Joined) -> str:
        """An ASOF join takes a single inequality, so the bound has to replace the one it has."""
        cutoff = self._written_cutoff(joined)
        return f"Compare {joined.clock} with {cutoff} in the ASOF condition instead"

    def _leak(self, joined: _Joined, by_event: bool, future_bound: exp.Expr | None) -> JoinResult:
        clock = joined.config.clock
        cutoff = self._written_cutoff(joined)
        if future_bound is not None:
            problem = (
                f"the time bound on {joined.name} can admit later-known rows: "
                f"{_short(future_bound)} (line {self._line(future_bound)})"
            )
        elif by_event:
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
        elif isinstance(node.parent, exp.Join) and _word(node.parent, "method") == "ASOF":
            fix = self._asof_fix(joined)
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
            if id(column) in allowed or self._independent_column(column, joined):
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
            columns = [
                c
                for c in node.find_all(exp.Column)
                if id(c) not in allowed and not self._independent_column(c, joined)
            ]
            if any(self._may_be(c, joined) for c in columns) and not _is_plain(node, frozenset()):
                raise _NotAnalyzed(
                    f"this condition may bound the join: {_short(node)} (line {self._line(node)})"
                )

    def _independent_column(self, column: exp.Column, joined: _Joined) -> bool:
        if not (self._union or self._features):
            return False
        home = self._column_scope.get(id(column))
        return (
            home in self._example_scopes
            and home is not joined.reference.scope
            and not home.is_root  # the step that joins the features may still bound one of them
        )

    def _may_be(self, column: exp.Column, joined: _Joined) -> bool:
        """Whether a column could carry a time of this join, erring towards yes."""
        home = self._column_scope.get(id(column))
        if any(home is step.scope for step in joined.lineage):
            return False  # the projecting CTEs' own select lists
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
                if joined.lineage and found.source is joined.lineage[-1].scope:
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
        alias = joined.alias if joined else (node.alias_or_name or table.alias_or_name).casefold()
        trace: tuple[str, ...] = ()
        if joined is not None:
            end = f"{joined.name}.{joined.config.clock}"
            if joined.clocks:
                trace = (joined.clock, end)
            else:
                trace = (alias, f"{joined.name} ({joined.config.clock} is not selected by the CTE)")
        return JoinResult(verdict, name, alias, line, column, message, trace, note)


def _only(node: exp.Expr, allowed: set[str]) -> bool:
    return not any(value for key, value in node.args.items() if key not in allowed)


def _integer(node: exp.Expr | None, expected: int) -> bool:
    return isinstance(node, exp.Literal) and not node.is_string and node.name == str(expected)


def _column_equality(condition: exp.Expr, a: str, a_key: str, b: str, b_key: str) -> bool:
    if not isinstance(condition, exp.EQ):
        return False
    left, right = _bare(condition.this), _bare(condition.expression)
    a_names, b_names = frozenset({a_key}), frozenset({b_key})
    return (_is_column(left, a, a_names) and _is_column(right, b, b_names)) or (
        _is_column(right, a, a_names) and _is_column(left, b, b_names)
    )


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


def _in_select_list(node: exp.Expr, select: exp.Expr) -> bool:
    while node.parent is not None and node.parent is not select:
        node = node.parent
    return node.parent is select and node.arg_key == "expressions"


def _names_read(reference: _Reference) -> tuple[set[str], bool]:
    """Columns that a SELECT may read from one of its tables, in any clause, and any ``*``."""
    select, scope = reference.scope.expression, reference.scope
    names = {
        column.name.casefold()
        for column in scope.columns
        if column.table.casefold() in {"", reference.alias}
    }
    for join in select.args.get("joins") or []:
        names |= {key.name.casefold() for key in join.args.get("using") or []}
    starred = any(
        item.is_star
        and (not isinstance(item, exp.Column) or item.table.casefold() == reference.alias)
        for item in _selects(reference)
    )
    return names, starred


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


def _projection(inner: _Reference, *, allow_windows: bool = False) -> dict[str, str]:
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
    items = select.selects
    if allow_windows:
        names = [item.alias_or_name.casefold() for item in items]
        if len(names) != len(set(names)):
            raise _NotAnalyzed("its CTE selects a window alias more than once")
        derived = [item for item in items if item.find(exp.Window)]
        if any(
            item.find(exp.Query)
            or any(c.table.casefold() not in {"", inner.alias} for c in columns)
            for item in derived
            for columns in [list(item.find_all(exp.Column))]
        ):
            raise _NotAnalyzed("its CTE does more than select, rename and rank columns")
        items = [item for item in items if item not in derived]
    outputs: dict[str, str] = {}
    for item in items:
        if item.is_star:
            star = item.this if isinstance(item, exp.Column) else item
            if len(items) > 1 or any(star.args.get(key) for key in _STAR_CHANGES):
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


def _has_key(keys: Collection[exp.Expr], tables: Collection[str], name: str) -> bool:
    return any(
        isinstance(key := _bare(item), exp.Column)
        and key.table.casefold() in tables
        and key.name.casefold() == name
        for item in keys
    )


def _plain_column(node: exp.Expr, alias: str, names: Collection[str]) -> bool:
    return (
        isinstance(node, exp.Column)
        and not node.args.get("db")
        and node.table.casefold() in {"", alias}
        and node.name.casefold() in names
    )


def _is_column(node: exp.Expr, alias: str, names: frozenset[str]) -> bool:
    node = _bare(node)
    return (
        isinstance(node, exp.Column)
        and not node.args.get("db")
        and node.table.casefold() == alias
        and node.name.casefold() in names
    )


def _upper_bound(condition: exp.Expr) -> tuple[exp.Expr, exp.Expr, bool] | None:
    """Put the earlier side of an inequality first and return whether it is strict."""
    if isinstance(condition, exp.LT | exp.LTE):
        return _bare(condition.this), _bare(condition.expression), isinstance(condition, exp.LT)
    if isinstance(condition, exp.GT | exp.GTE):
        return _bare(condition.expression), _bare(condition.this), isinstance(condition, exp.GT)
    return None


def _time_bound(
    condition: exp.Expr,
    is_clock: Callable[[exp.Expr], bool],
    is_cutoff: Callable[[exp.Expr], bool],
) -> CheckVerdict | None:
    if isinstance(condition, exp.Between):
        if condition.args.get("symmetric") or not is_clock(condition.this):
            return None
        low = _relative_time(condition.args["low"], is_cutoff)
        high = _relative_time(condition.args["high"], is_cutoff)
        if low is not None and low <= 0 and high is not None:
            return CheckVerdict.NO_FINDING if high <= 0 else CheckVerdict.LEAK001
        return None

    comparison = _upper_bound(condition)
    if comparison is None:
        return None
    early, late, strict = comparison
    if (
        type(early) is exp.Cast
        and type(late) is exp.Cast
        and early.to.is_type(exp.DataType.Type.DATE)
        and late.to.is_type(exp.DataType.Type.DATE)
        and is_clock(early.this)
        and is_cutoff(late.this)
    ):
        return CheckVerdict.NO_FINDING if strict else CheckVerdict.LEAK001

    if is_clock(early):
        cutoff_shift = _relative_time(late, is_cutoff)
        if cutoff_shift is not None:
            return CheckVerdict.NO_FINDING if cutoff_shift <= 0 else CheckVerdict.LEAK001
    if is_cutoff(late):
        arrival_shift = _relative_time(early, is_clock, allow_trunc=False)
        if arrival_shift is not None:
            return CheckVerdict.NO_FINDING if arrival_shift >= 0 else CheckVerdict.LEAK001
    return None


def _event_bound(
    condition: exp.Expr,
    is_event: Callable[[exp.Expr], bool],
    is_cutoff: Callable[[exp.Expr], bool],
) -> bool:
    """An upper bound on event time, which says nothing about when a row arrived.

    A bound some way before the cutoff may allow for a known delay, so it does not count.
    """
    if isinstance(condition, exp.Between):
        high = _relative_time(condition.args["high"], is_cutoff)
        if high is None or high < 0:
            return False
    elif comparison := _upper_bound(condition):
        if is_event(comparison[0]) and is_cutoff(comparison[1]):
            return True
        return _time_bound(condition, is_event, is_cutoff) is CheckVerdict.LEAK001
    return _time_bound(condition, is_event, is_cutoff) is not None


def _window_start(
    condition: exp.Expr,
    is_time: Callable[[exp.Expr], bool],
    is_cutoff: Callable[[exp.Expr], bool],
) -> bool:
    """A lower bound such as ``p.seen > e.cut - INTERVAL 30 DAY``. It keeps every later row."""
    comparison = _upper_bound(condition)
    return (
        comparison is not None
        and is_time(comparison[1])
        and _relative_time(comparison[0], is_cutoff) is not None
    )


def _relative_time(
    node: exp.Expr, is_base: Callable[[exp.Expr], bool], *, allow_trunc: bool = True
) -> int | None:
    """The sign of a supported offset from a clock value."""
    node = _bare(node)
    if is_base(node):
        return 0
    if (
        allow_trunc
        and isinstance(node, exp.TimestampTrunc)
        and isinstance(unit := node.args.get("unit"), exp.Var)
        and unit.name.upper() in _TRUNC_UNITS
        and is_base(node.this)
    ):
        return -1
    if not isinstance(node, exp.Add | exp.Sub) or not is_base(node.this):
        return None
    interval = _bare(node.expression)
    if not isinstance(interval, exp.Interval):
        return None
    unit = interval.args.get("unit")
    value = _bare(interval.this)
    if (
        not isinstance(unit, exp.Var)
        or unit.name.upper().rstrip("S") not in _INTERVAL_UNITS
        or not isinstance(value, exp.Literal)
        or not re.fullmatch(r"[+-]?[0-9]+", value.name)
    ):
        return None
    if not value.name.lstrip("+-0"):
        return 0
    negative = value.name.startswith("-") != isinstance(node, exp.Sub)
    return -1 if negative else 1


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
