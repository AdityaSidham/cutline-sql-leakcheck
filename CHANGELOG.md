# Changelog

## [0.2.0] - 2026-12-28

### Checker

- **`LEAK001`** now follows clocks through supported CTE chains, feature CTE joins, scalar subqueries, ASOF joins, and top-level `UNION ALL`. It handles relative `BETWEEN` ranges, literal intervals, and date truncation.
- **`LEAK002`** flags windows whose ordering, direction, or frame can read later arrivals, including source windows that run before the cutoff is applied.
- **`LEAK003`** flags source aggregates computed before the input rows are bounded by the example cutoff.
- `check` accepts directories and reports per-file errors and aggregate exit status. Reason-required inline waivers apply to one finding and appear in text and JSON reports.

### Verifier

- Lower later-known numeric values as well as raising them to expose leaks masked by `MIN()` and `MAX()`.
- Run with two repeatable shuffles in addition to reversing the source order to catch more unstable ties.

### Validation

- The 60-query DuckDB answer key scored **54 correct, 6 undecided, and 0 wrong** for `check`. `verify` matched all 60 labels.
- CI enforces the score floor and runs tests on Python 3.11, 3.12, and 3.13.

## 0.1.0

- Initial DuckDB verifier with read-only execution, later-known row removal, sample coverage, and repeated witnesses.
- Initial `LEAK001` rule for missing or incorrect arrival-time join bounds.
- Text and JSON reports, project configuration, and a five-query demo.

[0.2.0]: https://github.com/AdityaSidham/cutline-sql-leakcheck/releases/tag/v0.2.0
