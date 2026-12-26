"""The output contract, and comparison of two results by example ID and feature name.

DuckDB finds candidate differences exactly. Python then applies float tolerances to those few
rows, so large results stay in the database and no precision is lost on the way.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from numbers import Real

from .config import Config, Tolerance
from .models import Difference, LeakcheckError, Problem, VerifyVerdict
from .sandbox import Column, Sandbox, quote

_FLOAT = re.compile(r"\b(FLOAT|DOUBLE)\b")
_INTERVAL = re.compile(r"\bINTERVAL\b")
_LOSSY_IN_PYTHON = re.compile(r"\b(INTERVAL|TIMESTAMP_NS|TIME_NS)\b")
_INTEGER = re.compile(r"^U?(TINY|SMALL|BIG|HUGE)?INT(EGER)?$")
_TEXT = re.compile(r"\bVARCHAR\b")
_SHOWN = 5
_ROUNDING = Tolerance(absolute=1e-13, relative=1e-13)  # adding the same floats in another order
_CHUNK = 100  # features per query; DuckDB plans very wide queries slowly


def same_value(left: object, right: object, tolerance: Tolerance) -> bool:
    """Exact equality for everything except floats, including floats inside lists and structs."""
    if left is None or right is None:
        return left is right
    if isinstance(left, float) and isinstance(right, float):
        if left == right or (math.isnan(left) and math.isnan(right)):
            return True
        gap = abs(left - right)
        allowed = max(tolerance.absolute, tolerance.relative * max(abs(left), abs(right)))
        return math.isfinite(gap) and math.isfinite(allowed) and gap <= allowed
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            same_value(left[key], right[key], tolerance) for key in left
        )
    if isinstance(left, list | tuple) and isinstance(right, list | tuple):
        return len(left) == len(right) and all(
            same_value(a, b, tolerance) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, Real) != isinstance(right, Real):
        return False
    return bool(left == right)


@dataclass(frozen=True)
class Feature:
    column: Column
    order: int

    @property
    def has_float(self) -> bool:
        return bool(_FLOAT.search(self.column.type))

    def compared(self, alias: str) -> str:
        """What to compare, as a list of SQL expressions."""
        value = f"{alias}.{quote(self.column.name)}"
        if _INTERVAL.search(self.column.type):  # DuckDB treats 1 month and 30 days as equal
            return f"CAST({value} AS VARCHAR)"
        if _TEXT.search(self.column.type):  # bytes, because a collation can equate 'A' and 'a'
            exact = f"encode(CAST({value} AS VARCHAR))"
            return exact if self.column.type == "VARCHAR" else f"{value}, {exact}"
        return value

    def differs(self) -> str:
        return _distinct([self])


def _distinct(features: list[Feature]) -> str:
    left = ", ".join(feature.compared("b") for feature in features)
    right = ", ".join(feature.compared("r") for feature in features)
    return f"row({left}) IS DISTINCT FROM row({right})"


@dataclass
class Comparison:
    """Real differences, and floats that changed by less than the tolerance.

    ``rounding`` holds the changes in the last digits, ``close`` the larger ones.
    """

    differences: list[Difference] = field(default_factory=list)
    close: list[Difference] = field(default_factory=list)
    rounding: list[Difference] = field(default_factory=list)


class Contract:
    """Knows the expected examples and checks results against them."""

    def __init__(self, sandbox: Sandbox, config: Config) -> None:
        self._sandbox = sandbox
        self._tolerance = config.tolerance
        self._ids = config.examples.id
        self._cutoff = config.examples.cutoff
        self.features: list[Feature] = []
        self._id_names: list[str] = []
        table = config.examples.table
        keys = [sandbox.column(table, name) for name in self._ids]
        self._id_types = [key.type for key in keys]
        cutoff = quote(sandbox.column(table, self._cutoff).name)
        original = sandbox.original(table)
        names = [quote(key.name) for key in keys]
        any_null = " OR ".join(f"{name} IS NULL" for name in names)
        if not sandbox.count(f"SELECT count(*) FROM {original}"):
            raise LeakcheckError(f"'{table}' has no rows, so there is nothing to test")
        if nulls := sandbox.count(f"SELECT count(*) FROM {original} WHERE {any_null}"):
            raise LeakcheckError(f"'{table}' has {nulls} row(s) with a missing example ID")
        if nulls := sandbox.count(f"SELECT count(*) FROM {original} WHERE {cutoff} IS NULL"):
            raise LeakcheckError(f"'{table}' has {nulls} row(s) with a missing {self._cutoff}")
        repeats = sandbox.count(
            f"SELECT count(*) FROM (SELECT 1 FROM {original} "
            f"GROUP BY {', '.join(names)} HAVING count(*) > 1)"
        )
        if repeats:
            raise LeakcheckError(
                f"{repeats} example ID(s) appear more than once in '{table}'; "
                f"'id' ({', '.join(self._ids)}) must identify one row"
            )
        listed = ", ".join(f"{name} AS k{index}" for index, name in enumerate(names))
        self.examples = sandbox.make(
            "examples",
            f"SELECT {listed}, row_number() OVER (ORDER BY {', '.join(names)}) AS ord, "
            f"dense_rank() OVER (ORDER BY {cutoff}) AS cut FROM {original}",
        )

    def bind(self, columns: list[Column]) -> Problem | None:
        """Match the query's output columns to IDs and features."""
        by_name = {column.name.casefold(): column for column in columns}
        if len(by_name) != len(columns):
            names = [column.name.casefold() for column in columns]
            twice = sorted({name for name in names if names.count(name) > 1})
            return _invalid(f"the output has more than one column named {', '.join(twice)}")
        self._id_names = []
        for name, expected in zip(self._ids, self._id_types, strict=True):
            found = by_name.get(name.casefold())
            if found is None:
                return _invalid(f"the output has no column '{name}', which identifies the example")
            integers = _INTEGER.match(found.type) and _INTEGER.match(expected)
            if found.type != expected and not integers:
                return _invalid(
                    f"output column '{name}' is {found.type}, but the examples table has {expected}"
                )
            self._id_names.append(found.name)
        skip = {name.casefold() for name in self._ids}
        self.features = [
            Feature(column, order)
            for order, column in enumerate(columns)
            if column.name.casefold() not in skip
        ]
        cutoff = self._cutoff.casefold()
        if all(feature.column.name.casefold() == cutoff for feature in self.features):
            return _invalid("the output has no feature columns to compare")
        for feature in self.features:
            if feature.has_float and _LOSSY_IN_PYTHON.search(feature.column.type):
                raise LeakcheckError(
                    f"cannot compare column '{feature.column.name}' of type {feature.column.type}; "
                    "select its parts as separate columns"
                )
        return None

    def _match(self, result: str) -> str:
        return " AND ".join(
            f"x.k{index} = {result}.{quote(name)}" for index, name in enumerate(self._id_names)
        )

    def _shown_ids(self, alias: str, names: list[str]) -> str:
        parts = [f"CAST({alias}.{name} AS VARCHAR)" for name in names]
        return f"concat_ws(', ', {', '.join(parts)})"

    def _some(self, sql: str) -> tuple[int, str]:
        rows = self._sandbox.rows(sql)
        shown = "; ".join(str(row[0]) for row in rows[:_SHOWN])
        return len(rows), shown + ("; ..." if len(rows) > _SHOWN else "")

    def violation(self, result: str, cutoff: int | None = None) -> Problem | None:
        """Null, unknown and duplicate IDs. Duplicates count only within the compared group."""
        names = [quote(name) for name in self._id_names]
        any_null = " OR ".join(f"r.{name} IS NULL" for name in names)
        if nulls := self._sandbox.count(f"SELECT count(*) FROM {result} r WHERE {any_null}"):
            return _invalid(f"{nulls} output row(s) have a missing example ID")
        count, shown = self._some(
            f"SELECT DISTINCT {self._shown_ids('r', names)} FROM {result} r "
            f"WHERE NOT EXISTS (SELECT 1 FROM {self.examples} x WHERE {self._match('r')}) "
            "ORDER BY 1"
        )
        if count:
            return _invalid(f"{count} output ID(s) are not in the examples table: {shown}")
        keys = [f"k{index}" for index in range(len(names))]
        group = f"WHERE x.cut = {cutoff}" if cutoff is not None else ""
        count, shown = self._some(
            f"SELECT {self._shown_ids('x', keys)} FROM {self.examples} x "
            f"JOIN {result} r ON {self._match('r')} {group} "
            f"GROUP BY x.ord, {', '.join('x.' + key for key in keys)} "
            "HAVING count(*) > 1 ORDER BY x.ord"
        )
        if count:
            return _invalid(f"{count} example ID(s) appear more than once in the output: {shown}")
        return None

    def missing(self, result: str) -> Problem | None:
        keys = [f"k{index}" for index in range(len(self._id_names))]
        count, shown = self._some(
            f"SELECT {self._shown_ids('x', keys)} FROM {self.examples} x WHERE NOT EXISTS "
            f"(SELECT 1 FROM {result} r WHERE {self._match('r')}) ORDER BY x.ord"
        )
        if not count:
            return None
        return Problem(
            VerifyVerdict.ROW_COVERAGE_ERROR,
            f"{count} example(s) have no output row: {shown}. Every example needs exactly one "
            "row, including examples with no matching history",
        )

    def compare(self, baseline: str, result: str, cutoff: int | None = None) -> Comparison:
        """Examples whose row or features differ, optionally for one cutoff only."""
        ids = [f"CAST(x.k{index} AS VARCHAR)" for index in range(len(self._id_names))]
        group = f"x.cut = {cutoff} AND" if cutoff is not None else ""
        joined = (
            f"FROM {self.examples} x JOIN {baseline} b ON {self._match('b')} "
            f"LEFT JOIN {result} r ON {self._match('r')} WHERE {group}"
        )
        found = Comparison()
        for row in self._sandbox.rows(
            f"SELECT x.ord, {', '.join(ids)} {joined} r.rowid IS NULL ORDER BY x.ord"
        ):
            example = tuple(str(value) for value in row[1:])
            found.differences.append(Difference(example, int(str(row[0])), None, -1, None, None))
        for start in range(0, len(self.features), _CHUNK):
            features = self.features[start : start + _CHUNK]
            columns = ["x.ord", *ids]
            for feature in features:
                name = quote(feature.column.name)
                columns += [f"CAST(b.{name} AS VARCHAR)", f"CAST(r.{name} AS VARCHAR)"]
                columns += [f"b.{name}", f"r.{name}"] if feature.has_float else ["NULL", "NULL"]
                columns.append(feature.differs())
            changed = f"r.rowid IS NOT NULL AND {_distinct(features)}"
            wide = len(self.features) > _CHUNK  # then a cheap first look pays off
            if wide and not self._sandbox.count(f"SELECT count(*) {joined} {changed}"):
                continue
            for row in self._sandbox.rows(
                f"SELECT {', '.join(columns)} {joined} {changed} ORDER BY x.ord"
            ):
                self._sort_out(row, features, found)
        found.differences.sort(key=lambda d: (d.example_order, d.feature_order))
        found.close.sort(key=lambda d: (d.example_order, d.feature_order))
        return found

    def _sort_out(
        self, row: tuple[object, ...], features: list[Feature], found: Comparison
    ) -> None:
        first = 1 + len(self._id_names)
        example = tuple(str(value) for value in row[1:first])
        for index, feature in enumerate(features):
            shown_b, shown_r, raw_b, raw_r, differs = row[first + index * 5 :][:5]
            if not differs:
                continue
            difference = Difference(
                example,
                int(str(row[0])),
                feature.column.name,
                feature.order,
                None if shown_b is None else str(shown_b),
                None if shown_r is None else str(shown_r),
            )
            if not (feature.has_float and same_value(raw_b, raw_r, self._tolerance)):
                found.differences.append(difference)
            elif same_value(raw_b, raw_r, _ROUNDING):
                found.rounding.append(difference)
            else:
                found.close.append(difference)

    def differences(
        self, baseline: str, result: str, cutoff: int | None = None
    ) -> list[Difference]:
        return self.compare(baseline, result, cutoff).differences


def _invalid(why: str) -> Problem:
    return Problem(VerifyVerdict.INVALID_COMPARISON, why)
