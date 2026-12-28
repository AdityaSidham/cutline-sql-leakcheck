"""Expose leaks by altering rows that were not knowable yet and running the query again.

Any change in an example's result, caused only by rows that became known after that example's
cutoff, is direct evidence of a leak. No change is not evidence of safety.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import duckdb

from .compare import Contract
from .config import Config, KnownBy, TableName
from .guard import inspect_query
from .lineage import key_use
from .models import (
    Change,
    ChangeKind,
    Coverage,
    Difference,
    LeakcheckError,
    Problem,
    VerifyResult,
    VerifyVerdict,
    Witness,
)
from .sandbox import Column, Sandbox, quote, reason, text

DEFAULT_MAX_CUTOFFS = 200

_TIMES = frozenset(
    {
        "DATE",
        "TIMESTAMP",
        "TIMESTAMP_S",
        "TIMESTAMP_MS",
        "TIMESTAMP_NS",
        "TIMESTAMP WITH TIME ZONE",
    }
)
_NUMBERS = ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT")
_NUMERIC = frozenset({*_NUMBERS, *(f"U{name}" for name in _NUMBERS), "FLOAT", "DOUBLE"})


@dataclass(frozen=True)
class Cutoff:
    order: int
    shown: str
    literal: str


@dataclass(frozen=True)
class Experiment:
    cutoff: Cutoff
    change: Change


@dataclass
class _Outcome:
    differences: list[Difference] = field(default_factory=list)
    problem: Problem | None = None


def verify(
    query: str,
    database: Path,
    config: Config,
    max_cutoffs: int | None = DEFAULT_MAX_CUTOFFS,
) -> VerifyResult:
    """Test one query. ``max_cutoffs=None`` tests every distinct cutoff."""
    if max_cutoffs is not None and max_cutoffs < 1:
        raise LeakcheckError("--max-cutoffs must be at least 1, or 'all'")
    with Sandbox(database, config) as sandbox:
        return _Verifier(query, sandbox, config).run(max_cutoffs)


class _Verifier:
    def __init__(self, query: str, sandbox: Sandbox, config: Config) -> None:
        self._query = query
        self._sandbox = sandbox
        self._config = config
        self._notes: list[str] = []
        self._problems: list[Problem] = []
        self._replacements: dict[Change, str] = {}
        self._coverage = Coverage()
        self._noisy: set[int] = set()  # features whose floats depend on the order of rows
        self._close: dict[tuple[int, int], tuple[Difference, str]] = {}
        self._rounded: set[tuple[int, int]] = set()

    def run(self, max_cutoffs: int | None) -> VerifyResult:
        facts = inspect_query(self._sandbox.connection, self._query, self._config)
        self._used = [
            name for name in self._config.timed if TableName.parse(name).key in facts.tables
        ]
        self._check_types()
        self._check_missing_times()
        self._describe_assumptions()
        if facts.unstable:
            return self._stop(
                _inconclusive(
                    f"the query uses {', '.join(facts.unstable)}, so its result can change "
                    "between runs. Replace this with a fixed value"
                )
            )
        self._contract = Contract(self._sandbox, self._config)
        problem = self._baseline()
        if problem is not None:
            return self._stop(problem)
        self._prepare_value_changes()
        experiments = self._plan(max_cutoffs)
        return self._test(experiments)

    def _stop(self, problem: Problem) -> VerifyResult:
        return VerifyResult(
            problem.verdict,
            problems=[problem, *self._problems],
            coverage=self._coverage,
            notes=self._notes,
        )

    # Checks before the first run

    def _clock(self, name: str) -> str:
        return quote(self._sandbox.column(name, self._config.sources[name].clock).name)

    def _check_types(self) -> None:
        examples = self._config.examples
        cutoff = self._sandbox.column(examples.table, examples.cutoff)
        if cutoff.type not in _TIMES:
            raise LeakcheckError(
                f"'{examples.table}.{cutoff.name}' is {cutoff.type}; a cutoff must be a date or "
                "timestamp"
            )
        for name, source in self._config.timed.items():
            clock = self._sandbox.column(name, source.clock)
            if clock.type != cutoff.type:
                raise LeakcheckError(
                    f"'{name}.{clock.name}' is {clock.type}, but the cutoff "
                    f"'{examples.table}.{cutoff.name}' is {cutoff.type}. Comparing different "
                    "types can hide part of a day or second, so convert one of them first"
                )
            if source.event_time is not None:
                self._sandbox.column(name, source.event_time)
            if source.raise_column is not None:
                column = self._sandbox.column(name, source.raise_column)
                if column.type not in _NUMERIC and not column.type.startswith("DECIMAL"):
                    raise LeakcheckError(
                        f"raise_column '{name}.{column.name}' is {column.type}; it must be a number"
                    )

    def _check_missing_times(self) -> None:
        """Runs on whole tables, before any filter: ``NULL <= cutoff`` would hide such rows."""
        for name in self._used:
            clock = self._clock(name)
            missing = self._sandbox.count(
                f"SELECT count(*) FROM {self._sandbox.original(name)} WHERE {clock} IS NULL"
            )
            if missing:
                raise LeakcheckError(
                    f"'{name}' has {missing} row(s) with no {self._config.sources[name].clock}, "
                    "so it is unknown when they became knowable. Fill or exclude them first"
                )

    def _describe_assumptions(self) -> None:
        examples = self._config.examples
        for name in self._used:
            source = self._config.sources[name]
            if source.known_by is KnownBy.EVENT_TIME:
                self._notes.append(
                    f"{name}: known by event time ({source.clock}); assumes rows arrive instantly."
                )
        named = {examples.cutoff.casefold(), *(name.casefold() for name in examples.id)}
        extra = [
            c.name for key, c in self._sandbox.columns[examples.table].items() if key not in named
        ]
        if extra:
            self._notes.append(
                f"Assumed knowable at the cutoff: {examples.table} columns {', '.join(extra)}. "
                "A label among them would not be detected."
            )
        if self._sandbox.column(examples.table, examples.cutoff).type == "DATE":
            self._notes.append("Cutoffs are dates: rows dated the same day count as known.")

    # Baseline

    def _baseline(self) -> Problem | None:
        try:
            columns = self._sandbox.describe(self._query)
        except duckdb.Error as error:
            raise LeakcheckError(f"the query does not run: {reason(error)}") from None
        if problem := self._contract.bind(columns):
            return problem
        try:
            self._base = self._sandbox.make("baseline", self._query)
        except duckdb.Error as error:
            raise LeakcheckError(f"the query does not run: {reason(error)}") from None
        if problem := self._contract.violation(self._base) or self._contract.missing(self._base):
            return problem
        if not self._repeats("again"):
            return _inconclusive("two identical runs gave different results")
        row = "row_number() OVER ()"
        orders = (
            ("reversed", f"{row} DESC"),
            ("shuffled_1", f"hash({row}, 2), {row}"),
            ("shuffled_2", f"hash({row}, 31), {row}"),
        )
        try:
            for label, order in orders:
                for name in self._config.sources:
                    self._sandbox.set_view(name, tail=f"ORDER BY {order}")
                if not self._repeats(label):
                    arrangement = "reverse order" if label == "reversed" else "a shuffled order"
                    return _inconclusive(
                        f"the result depends on row order: feeding the same rows in {arrangement} "
                        "changed it. Look for LIMIT, first(), any_value() or ties in ORDER BY"
                    )
        finally:
            for name in self._config.sources:
                self._sandbox.set_view(name)
        return None

    def _repeats(self, label: str) -> bool:
        try:
            result = self._sandbox.make(label, self._query)
        except duckdb.Error:
            return False
        if self._contract.violation(result) is not None:
            return False
        compared = self._contract.compare(self._base, result)
        self._noisy |= {difference.feature_order for difference in compared.close}
        return not compared.differences

    # Changing values

    def _prepare_value_changes(self) -> None:
        without = []
        for name in self._used:
            configured = self._config.sources[name].raise_column
            if configured is None:
                without.append(name)
                continue
            if why := key_use(self._query, name, configured):
                self._problems.append(
                    _inconclusive(f"changing {name}.{configured} was not tested: {why}")
                )
                continue

            column = self._sandbox.column(name, configured)
            raised = self._replacement(name, column, ChangeKind.RAISE)
            lowered = self._replacement(name, column, ChangeKind.LOWER)
            if (
                raised is None
                and lowered is None
                and not self._sandbox.count(
                    f"SELECT count({quote(column.name)}) FROM {self._sandbox.original(name)}"
                )
            ):
                self._notes.append(f"{name}.{column.name} has no values to raise or lower.")
                continue
            if raised is None:
                self._problems.append(
                    _inconclusive(
                        f"raising {name}.{column.name} was not tested: no finite {column.type} "
                        "value above its maximum could be stored"
                    )
                )
            else:
                self._replacements[Change(ChangeKind.RAISE, (name,), column.name)] = raised
            if lowered is None:
                self._notes.append(
                    f"Lowering {name}.{column.name} skipped: no finite {column.type} value below "
                    "its minimum could be stored."
                )
            else:
                self._replacements[Change(ChangeKind.LOWER, (name,), column.name)] = lowered

        if without:
            where = "" if len(without) == len(self._used) else f" for {', '.join(without)}"
            self._notes.append(
                f"Value changes skipped{where}: no raise_column configured, so leaks hidden by "
                "MAX() or MIN() were not tested."
            )

    def _replacement(self, name: str, column: Column, direction: ChangeKind) -> str | None:
        table, field_name = self._sandbox.original(name), quote(column.name)
        kind = column.type
        formulas: tuple[str, ...]
        if direction is ChangeKind.RAISE:
            extreme, operator = "max", ">"
            formulas = ("greatest(m, 0) * 2 + 1", "greatest(m, 0) + 1")
        else:
            extreme, operator = "min", "<"
            formulas = _lower_formulas(kind)

        for formula in formulas:
            # Read back the typed value exactly as the experiment will use it.
            shown, usable = self._sandbox.rows(
                f"SELECT shown, CAST(shown AS {kind}) {operator} m AND "
                f"isfinite(CAST(CAST(shown AS {kind}) AS DOUBLE)) "
                f"FROM (SELECT m, CAST(TRY(CAST({formula} AS {kind})) AS VARCHAR) AS shown "
                f"FROM (SELECT {extreme}({field_name}) AS m FROM {table}))"
            )[0]
            if shown is not None and usable:
                return f"CAST({text(str(shown))} AS {kind})"
        return None

    # Planning

    def _plan(self, max_cutoffs: int | None) -> list[Experiment]:
        examples = self._config.examples
        table = self._sandbox.original(examples.table)
        column = self._sandbox.column(examples.table, examples.cutoff)
        cut = quote(column.name)
        rows = self._sandbox.rows(
            f"SELECT dense_rank() OVER (ORDER BY c), CAST(c AS VARCHAR), "
            f"CAST(CAST(c AS VARCHAR) AS {column.type}) = c "
            f"FROM (SELECT DISTINCT {cut} AS c FROM {table}) ORDER BY 1"
        )
        if not all(row[2] for row in rows):  # pragma: no cover - DuckDB round-trips these types
            raise LeakcheckError("a cutoff could not be reproduced exactly")
        cutoffs = [
            Cutoff(int(str(row[0])), str(row[1]), f"CAST({text(str(row[1]))} AS {column.type})")
            for row in rows
        ]
        rows_after = {name: self._last_testable(name, None) for name in self._used}
        changed_sources = {change.sources[0]: change.column for change in self._replacements}
        values_after = {
            name: self._last_testable(name, column) for name, column in changed_sources.items()
        }
        testable = [c for c in cutoffs if any(c.order <= last for last in rows_after.values())]
        chosen = _sample(testable, max_cutoffs)
        planned = []
        for cutoff in chosen:
            active = [name for name in self._used if cutoff.order <= rows_after[name]]
            planned += [Experiment(cutoff, Change(ChangeKind.REMOVE, (name,))) for name in active]
            if len(active) > 1:
                everything = Change(ChangeKind.REMOVE_ALL, tuple(self._config.timed))
                planned.append(Experiment(cutoff, everything))
            planned += [
                Experiment(cutoff, change)
                for change in self._replacements
                if cutoff.order <= values_after[change.sources[0]]
            ]
        self._describe_value_changes(chosen, planned, changed_sources)

        cover = self._coverage
        cover.cutoffs_total = len(cutoffs)
        cover.cutoffs_testable = len(testable)
        cover.cutoffs_tested = len(chosen)
        cover.examples_total = self._sandbox.count(f"SELECT count(*) FROM {table}")
        orders = ", ".join(str(c.order) for c in chosen) or "NULL"
        cover.examples_tested = self._sandbox.count(
            f"SELECT count(*) FROM {self._contract.examples} WHERE cut IN ({orders})"
        )
        cover.kinds_of_change = len(
            {e.change.kind if e.change.column else ChangeKind.REMOVE for e in planned}
        )
        cover.experiments = len(planned)
        return planned

    def _last_testable(self, name: str, column: str | None) -> int:
        """The rank of the last cutoff that still has later-known rows (or non-NULL values)."""
        examples = self._config.examples
        cut = quote(self._sandbox.column(examples.table, examples.cutoff).name)
        only = f"WHERE {quote(column)} IS NOT NULL" if column else ""
        return self._sandbox.count(
            f"SELECT count(DISTINCT {cut}) FROM {self._sandbox.original(examples.table)} "
            f"WHERE {cut} < (SELECT max({self._clock(name)}) "
            f"FROM {self._sandbox.original(name)} {only})"
        )

    def _describe_value_changes(
        self, chosen: list[Cutoff], planned: list[Experiment], columns: dict[str, str | None]
    ) -> None:
        tested = {e.change.sources[0] for e in planned if e.change.column is not None}
        for name, configured in columns.items():
            assert configured is not None
            if name not in tested:
                self._notes.append(
                    f"{name}.{configured} had no later-known values to change at any tested cutoff."
                )
            if not chosen:
                continue
            nulls = self._sandbox.count(
                f"SELECT count(*) FROM {self._sandbox.original(name)} "
                f"WHERE {quote(configured)} IS NULL AND {self._clock(name)} > {chosen[0].literal}"
            )
            if nulls:
                self._notes.append(
                    f"{nulls} later-known NULL value(s) in {name}.{configured} were left unchanged."
                )

    # Experiments

    def _apply(self, experiment: Experiment) -> None:
        change, cutoff = experiment.change, experiment.cutoff.literal
        for name in change.sources:
            clock = self._clock(name)
            if change.column is None:
                self._sandbox.set_view(name, tail=f"WHERE {clock} <= {cutoff}")
                continue
            column = quote(change.column)
            value = self._replacements[change]
            self._sandbox.set_view(
                name,
                f"* REPLACE (CASE WHEN {clock} > {cutoff} AND {column} IS NOT NULL "
                f"THEN {value} ELSE {column} END AS {column})",
            )

    def _run(self, experiment: Experiment) -> _Outcome:
        what = f"{experiment.change.describe()} at cutoff {experiment.cutoff.shown}"
        order = experiment.cutoff.order
        self._apply(experiment)
        try:
            result = self._sandbox.make("changed", self._query)
            if problem := self._contract.violation(result, order):
                return _Outcome(problem=Problem(problem.verdict, f"with {what}: {problem.reason}"))
            compared = self._contract.compare(self._base, result, order)
            for difference in compared.close:
                place = (difference.example_order, difference.feature_order)
                self._close.setdefault(place, (difference, what))
            self._rounded |= {(d.example_order, d.feature_order) for d in compared.rounding}
            return _Outcome(compared.differences)
        except duckdb.Error as error:
            return _Outcome(
                problem=_inconclusive(f"with {what}, the query failed: {reason(error)}")
            )
        finally:
            for name in experiment.change.sources:
                self._sandbox.set_view(name)

    def _test(self, experiments: list[Experiment]) -> VerifyResult:
        if not experiments:
            why = (
                "no source has rows that became known after any cutoff"
                if self._used
                else "the query reads no source with a known_by time"
            )
            return self._stop(_inconclusive(f"nothing could be tested: {why}"))
        suspects: list[tuple[Experiment, list[Difference]]] = []
        for experiment in experiments:
            outcome = self._run(experiment)
            if outcome.problem is not None:
                self._problems.append(outcome.problem)
            elif outcome.differences:
                suspects.append((experiment, outcome.differences))
        witnesses = self._confirm(suspects)
        self._describe_close({w.place[1:] for w in witnesses})
        if witnesses:
            verdict = VerifyVerdict.LEAK_EXPOSED
        elif any(p.verdict is VerifyVerdict.INVALID_COMPARISON for p in self._problems):
            verdict = VerifyVerdict.INVALID_COMPARISON
        elif self._problems:
            verdict = VerifyVerdict.INCONCLUSIVE
        else:
            verdict = VerifyVerdict.NO_LEAK_EXPOSED
        return VerifyResult(verdict, witnesses, self._problems, self._coverage, self._notes)

    def _describe_close(self, exposed: set[tuple[int, int]]) -> None:
        """Never let a change below the float tolerance pass without a word."""
        close = {place: seen for place, seen in self._close.items() if place not in exposed}
        rounded = self._rounded - exposed - close.keys()
        if self._config.tolerance.widened:
            if count := len(close) + len(rounded):
                self._notes.append(
                    f"{count} float value(s) changed by less than the configured tolerance."
                )
            return
        real = [close[place] for place in sorted(close) if place[1] not in self._noisy]
        if count := len(rounded) + len(close) - len(real):
            self._notes.append(
                f"{count} float value(s) changed by less than the tolerance, which was treated as "
                "rounding."
            )
        if real:
            first, what = real[0]
            self._problems.append(
                _inconclusive(
                    f"{len(real)} float value(s) changed by less than the tolerance, but by more "
                    f"than rounding usually does. The first is {first.feature} of example "
                    f"{', '.join(first.example)}: {first.baseline} became {first.changed} with "
                    f"{what}. Set a smaller tolerance to count this as a leak, or a larger one to "
                    "accept it"
                )
            )

    def _confirm(self, suspects: list[tuple[Experiment, list[Difference]]]) -> list[Witness]:
        """Rerun the baseline once, and each experiment that showed a difference."""
        if not suspects:
            return []
        self._coverage.reruns = 1
        if not self._repeats("confirm"):
            self._problems.append(
                _inconclusive("a difference appeared, but the baseline did not repeat")
            )
            return []
        witnesses = []
        for experiment, before in suspects:
            self._coverage.reruns += 1
            if self._run(experiment).differences != before:
                self._problems.append(
                    _inconclusive(
                        f"a difference with {experiment.change.describe()} at cutoff "
                        f"{experiment.cutoff.shown} did not repeat"
                    )
                )
                continue
            cutoff = experiment.cutoff
            witnesses += [
                Witness(cutoff.shown, cutoff.order, experiment.change, difference)
                for difference in before
            ]
        return sorted(witnesses, key=lambda witness: witness.place)


def _lower_formulas(kind: str) -> tuple[str, ...]:
    if kind.startswith("U"):
        return ("0",)
    formulas = ("least(m, 0) * 2 - 1", "least(m, 0) - 1")
    if kind in {"FLOAT", "DOUBLE"}:
        return (*formulas, f"nextafter(m, CAST('-inf' AS {kind}))")
    if kind.startswith("DECIMAL"):
        scale = int(kind.rsplit(",", 1)[1].rstrip(")"))
        if scale:
            return (*formulas, "m - 0." + "0" * (scale - 1) + "1")
    return formulas


def _sample(cutoffs: list[Cutoff], limit: int | None) -> list[Cutoff]:
    """An evenly spaced, repeatable sample that keeps the first and last cutoff."""
    if limit is None or len(cutoffs) <= limit:
        return cutoffs
    if limit == 1:
        return cutoffs[:1]
    last = len(cutoffs) - 1
    return [cutoffs[index * last // (limit - 1)] for index in range(limit)]


def _inconclusive(why: str) -> Problem:
    return Problem(VerifyVerdict.INCONCLUSIVE, why)
