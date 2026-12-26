"""Text and JSON output. Nothing here says "safe": a clean run only exposed nothing."""

from __future__ import annotations

import json
from collections import Counter
from importlib.metadata import version
from typing import Any

from . import __version__
from .config import Config
from .models import (
    ChangeKind,
    CheckResult,
    CheckVerdict,
    Problem,
    VerifyResult,
    VerifyVerdict,
    Witness,
)

SCHEMA_VERSION = 1
_MAX_PROBLEMS = 5
_MAX_VALUE = 80
_MAX_FEATURES = 10
_MAX_WITNESSES = 100


def _clean(value: str | None) -> str:
    """A value on one line, without control characters that could garble a terminal."""
    if value is None:
        return "NULL"
    shown = "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in value)
    return shown if len(shown) <= _MAX_VALUE else shown[: _MAX_VALUE - 3] + "..."


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


# verify


def _at_first_place(result: VerifyResult) -> list[Witness]:
    """Every change that produced the first witness's difference, single sources first."""
    first = result.witnesses[0]
    same = [witness for witness in result.witnesses if witness.place == first.place]
    return sorted(same, key=lambda witness: list(ChangeKind).index(_rank(witness)))


def _rank(witness: Witness) -> ChangeKind:
    """Order: removing one source, then raising a value, then removing everything."""
    swap = {ChangeKind.RAISE: ChangeKind.REMOVE_ALL, ChangeKind.REMOVE_ALL: ChangeKind.RAISE}
    return swap.get(witness.change.kind, witness.change.kind)


def _sources(found: list[Witness], config: Config) -> list[str]:
    alone = list(
        dict.fromkeys(
            witness.change.sources[0]
            for witness in found
            if witness.change.kind is not ChangeKind.REMOVE_ALL
        )
    )
    if alone:
        return [
            f"source: {name} (reproduced alone), known by {config.sources[name].clock}"
            for name in alone
        ]
    names = ", ".join(found[0].change.sources)
    return [
        f"reproduced when removing all configured sources together: [{names}]",
        "This list may include unrelated sources.",
    ]


def _leak_lines(result: VerifyResult, config: Config) -> list[str]:
    found = _at_first_place(result)
    first = found[0]
    difference = first.difference
    title = difference.feature or "dataset membership"
    lines = [
        f"{result.verdict}  {_clean(title)}",
        f"  example {_clean(', '.join(difference.example))}, cutoff {first.cutoff}",
    ]
    change = first.change.describe()
    if difference.feature is None:
        lines.append(f"  its row disappears with {change}")
    else:
        before, after = _clean(difference.baseline), _clean(difference.changed)
        lines.append(f"  baseline: {before}    with {change}: {after}")
    lines += [f"  {line}" for line in _sources(found, config)]
    parts = _feature_counts(affected_examples(result))
    total = len({witness.difference.example for witness in result.witnesses})
    tested = _plural(result.coverage.examples_tested, "tested example")
    lines.append(f"  affected: {total} of {tested} ({parts})")
    return lines + [f"  {line}" for line in _other_sources(result, found, config)]


def _feature_counts(counts: dict[str, int]) -> str:
    parts = [f"{_clean(name)}: {count}" for name, count in list(counts.items())[:_MAX_FEATURES]]
    if len(counts) > _MAX_FEATURES:
        parts.append(f"... and {len(counts) - _MAX_FEATURES} more")
    return ", ".join(parts)


def _other_sources(result: VerifyResult, shown: list[Witness], config: Config) -> list[str]:
    """Leaks the first example does not explain, so that fixing it is not the end of the story."""
    alone = [w for w in result.witnesses if w.change.kind is not ChangeKind.REMOVE_ALL]
    named = {w.change.sources[0] for w in shown if w.change.kind is not ChangeKind.REMOVE_ALL}
    lines = []
    for name in config.timed:
        mine = [w for w in alone if w.change.sources[0] == name]
        if mine and name not in named:
            lines.append(
                f"also leaks: {name} (reproduced alone), known by {config.sources[name].clock} "
                f"({_feature_counts(_count(mine))})"
            )
    explained = {w.place for w in alone} | {w.place for w in shown}
    together = [w for w in result.witnesses if w.place not in explained]
    if together and named:
        lines.append(
            "also leaks only when removing all configured sources together "
            f"({_feature_counts(_count(together))})"
        )
    return lines


def affected_examples(result: VerifyResult) -> dict[str, int]:
    """How many examples each feature leaks into."""
    return _count(result.witnesses)


def _count(witnesses: list[Witness]) -> dict[str, int]:
    pairs = {
        (witness.difference.feature_order, witness.difference.feature, witness.difference.example)
        for witness in witnesses
    }
    counts = Counter((order, feature or "row disappears") for order, feature, _ in pairs)
    return {feature: counts[order, feature] for order, feature in sorted(counts)}


def _problem_lines(problems: list[Problem], main: bool) -> list[str]:
    unique = list(dict.fromkeys(problems))
    lines = [] if main else ["Not checked:"]
    for problem in unique[:_MAX_PROBLEMS]:
        prefix = "  " if main else f"  {problem.verdict}: "
        lines.append(prefix + _wrap_free(problem.reason))
    if len(unique) > _MAX_PROBLEMS:
        lines.append(f"  ... and {len(unique) - _MAX_PROBLEMS} more")
    return lines


def _wrap_free(message: str) -> str:
    return "".join(c if c.isprintable() else " " for c in message)


def _coverage_line(result: VerifyResult) -> str:
    cover = result.coverage
    cutoffs = "cutoff" if cover.cutoffs_testable == 1 else "cutoffs"
    return (
        f"{cover.cutoffs_tested} of {cover.cutoffs_testable} {cutoffs} x "
        f"{_plural(cover.kinds_of_change, 'change')}"
    )


def verify_text(result: VerifyResult, config: Config) -> str:
    cover = result.coverage
    lines: list[str] = []
    if result.verdict is VerifyVerdict.LEAK_EXPOSED:
        lines += _leak_lines(result, config)
        lines.append(f"  tested: {_coverage_line(result)}")
        if result.problems:
            lines += _problem_lines(result.problems, main=False)
    elif result.verdict is VerifyVerdict.NO_LEAK_EXPOSED:
        lines.append(
            f"No leak exposed by {_coverage_line(result)}. "
            "Another cutoff or change could still expose one."
        )
    else:
        lines.append(str(result.verdict))
        lines += _problem_lines(result.problems, main=True)
        if cover.experiments:
            lines.append(f"  Nothing else was exposed by {_coverage_line(result)}.")
    if cover.cutoffs_untestable and cover.experiments:
        lines.append(
            f"{_plural(cover.cutoffs_untestable, 'cutoff')} had no later-known rows, so there was "
            "nothing to change."
        )
    notes = list(result.notes)
    if cover.experiments:
        tolerance = config.tolerance
        notes.append(
            f"Floats match within {tolerance.absolute:g} absolute or "
            f"{tolerance.relative:g} relative."
        )
    if notes:
        lines.append("Notes:")
        lines += [f"  - {_wrap_free(note)}" for note in notes]
    return "\n".join(lines)


def versions() -> dict[str, str]:
    return {
        "sql_leakcheck": __version__,
        "duckdb": version("duckdb"),
        "sqlglot": version("sqlglot"),
    }


def _dump(data: dict[str, Any]) -> str:
    return json.dumps({"schema_version": SCHEMA_VERSION, "versions": versions(), **data}, indent=2)


def _listed(witnesses: list[Witness]) -> list[Witness]:
    """The first witnesses, always including one for each feature and change."""
    first: dict[tuple[object, ...], int] = {}
    for index, witness in enumerate(witnesses):
        first.setdefault((witness.difference.feature_order, witness.change), index)
    chosen = set(first.values())
    for index in range(len(witnesses)):
        if len(chosen) >= _MAX_WITNESSES:
            break
        chosen.add(index)
    return [witnesses[index] for index in sorted(chosen)]


def verify_json(result: VerifyResult, config: Config, query: str) -> str:
    cover = result.coverage
    return _dump(
        {
            "command": "verify",
            "query": query,
            "verdict": str(result.verdict),
            "exit_code": result.exit_code,
            "witnesses": [
                {
                    "example": list(witness.difference.example),
                    "cutoff": witness.cutoff,
                    "feature": witness.difference.feature,
                    "row_disappeared": witness.difference.feature is None,
                    "baseline": witness.difference.baseline,
                    "changed": witness.difference.changed,
                    "change": str(witness.change.kind),
                    "sources": list(witness.change.sources),
                    "raised_column": witness.change.column,
                }
                for witness in _listed(result.witnesses)
            ],
            "witnesses_total": len(result.witnesses),
            "affected_examples": affected_examples(result),
            "not_checked": [
                {"verdict": str(problem.verdict), "reason": problem.reason}
                for problem in dict.fromkeys(result.problems)
            ],
            "coverage": {
                "cutoffs_total": cover.cutoffs_total,
                "cutoffs_testable": cover.cutoffs_testable,
                "cutoffs_tested": cover.cutoffs_tested,
                "examples_total": cover.examples_total,
                "examples_tested": cover.examples_tested,
                "kinds_of_change": cover.kinds_of_change,
                "experiments": cover.experiments,
                "confirmation_reruns": cover.reruns,
            },
            "tolerance": config.tolerance.model_dump(),
            "notes": result.notes,
        }
    )


# check


def check_text(result: CheckResult, query: str) -> str:
    if not result.joins:
        return "No time-based source is used, so there was nothing to check."
    lines = []
    for join in result.joins:
        name = (
            join.source if join.alias == join.source.casefold() else f"{join.source} {join.alias}"
        )
        lines.append(f"{query}:{join.line}:{join.column}: {join.verdict}  {name}")
        lines.append(f"  {_wrap_free(join.message)}")
        if join.trace:
            lines.append(f"  trace: {' -> '.join(join.trace)}")
        if join.note:
            lines.append(f"  note: {join.note}")
    if any(join.verdict is CheckVerdict.NOT_ANALYZED for join in result.joins):
        lines.append("NOT ANALYZED is not a pass. Run 'sql-leakcheck verify' to test the query.")
    return "\n".join(lines)


def check_json(result: CheckResult, query: str) -> str:
    return _dump(
        {
            "command": "check",
            "query": query,
            "exit_code": result.exit_code,
            "joins": [
                {
                    "verdict": str(join.verdict),
                    "source": join.source,
                    "alias": join.alias,
                    "line": join.line,
                    "column": join.column,
                    "message": join.message,
                    "trace": list(join.trace),
                    "note": join.note,
                }
                for join in result.joins
            ],
        }
    )


def error_json(message: str) -> str:
    return _dump({"error": message, "exit_code": 2})
