"""Result types shared by the verifier, the static rule and the reports."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

EXIT_OK = 0
EXIT_LEAK = 1
EXIT_NOT_CHECKED = 2


class LeakcheckError(Exception):
    """A problem the user can fix. Printed as one readable message; the exit code is 2."""


class VerifyVerdict(StrEnum):
    LEAK_EXPOSED = "LEAK EXPOSED"
    NO_LEAK_EXPOSED = "NO LEAK EXPOSED"
    ROW_COVERAGE_ERROR = "ROW COVERAGE ERROR"
    INVALID_COMPARISON = "INVALID COMPARISON"
    INCONCLUSIVE = "INCONCLUSIVE"

    @property
    def exit_code(self) -> int:
        if self is VerifyVerdict.LEAK_EXPOSED:
            return EXIT_LEAK
        return EXIT_OK if self is VerifyVerdict.NO_LEAK_EXPOSED else EXIT_NOT_CHECKED


class ChangeKind(StrEnum):
    REMOVE = "remove"
    REMOVE_ALL = "remove_all"
    RAISE = "raise"
    LOWER = "lower"


@dataclass(frozen=True)
class Change:
    """One way of altering rows that became known after a cutoff."""

    kind: ChangeKind
    sources: tuple[str, ...]
    column: str | None = None

    def describe(self) -> str:
        if self.kind is ChangeKind.RAISE:
            return f"later-known {self.sources[0]}.{self.column} values raised above the maximum"
        if self.kind is ChangeKind.LOWER:
            return f"later-known {self.sources[0]}.{self.column} values lowered below the minimum"
        if self.kind is ChangeKind.REMOVE:
            return f"later-known {self.sources[0]} rows removed"
        return "later-known rows removed from all sources"


@dataclass(frozen=True)
class Difference:
    """One example whose result changed. ``feature`` is None when the whole row disappeared."""

    example: tuple[str, ...]
    example_order: int
    feature: str | None
    feature_order: int
    baseline: str | None
    changed: str | None


@dataclass(frozen=True)
class Witness:
    cutoff: str
    cutoff_order: int
    change: Change
    difference: Difference

    @property
    def place(self) -> tuple[int, int, int]:
        """Earliest cutoff, then lowest ID, then a missing row, then column order."""
        return (self.cutoff_order, self.difference.example_order, self.difference.feature_order)


@dataclass(frozen=True)
class Problem:
    """Something that could not be checked, and why."""

    verdict: VerifyVerdict
    reason: str


@dataclass
class Coverage:
    cutoffs_total: int = 0
    cutoffs_testable: int = 0
    cutoffs_tested: int = 0
    examples_total: int = 0
    examples_tested: int = 0
    kinds_of_change: int = 0
    experiments: int = 0
    reruns: int = 0

    @property
    def cutoffs_untestable(self) -> int:
        return self.cutoffs_total - self.cutoffs_testable


@dataclass
class VerifyResult:
    verdict: VerifyVerdict
    witnesses: list[Witness] = field(default_factory=list)
    problems: list[Problem] = field(default_factory=list)
    coverage: Coverage = field(default_factory=Coverage)
    notes: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return self.verdict.exit_code


class CheckVerdict(StrEnum):
    LEAK001 = "LEAK001"
    LEAK002 = "LEAK002"
    LEAK003 = "LEAK003"
    NO_FINDING = "NO FINDING"
    NOT_ANALYZED = "NOT ANALYZED"

    @property
    def is_leak(self) -> bool:
        return self in {self.LEAK001, self.LEAK002, self.LEAK003}


@dataclass(frozen=True)
class Waiver:
    """A comment that silences one finding. ``rule`` is None when the comment was not understood."""

    rule: CheckVerdict | None
    line: int
    reason: str


@dataclass(frozen=True)
class JoinResult:
    """The static verdict for one use of one time-based source."""

    verdict: CheckVerdict
    source: str
    alias: str
    line: int
    column: int
    message: str
    trace: tuple[str, ...] = ()
    note: str | None = None
    waiver: Waiver | None = None


@dataclass
class CheckResult:
    joins: list[JoinResult]
    unused_waivers: list[Waiver] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        verdicts = {join.verdict for join in self.joins if join.waiver is None}
        if any(verdict.is_leak for verdict in verdicts):
            return EXIT_LEAK
        return EXIT_NOT_CHECKED if CheckVerdict.NOT_ANALYZED in verdicts else EXIT_OK


@dataclass(frozen=True)
class FileCheck:
    query: str
    result: CheckResult | str

    @property
    def exit_code(self) -> int:
        return EXIT_NOT_CHECKED if isinstance(self.result, str) else self.result.exit_code
