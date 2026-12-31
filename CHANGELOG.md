# Changelog

## [0.2.1] - 2026-12-31

### Fixed: queries that leaked but got `NO FINDING`

- A source window's result used in `ON`, `HAVING`, `QUALIFY`, `ORDER BY`, or through `*`. Only plain uses in the `SELECT` list were counted before.
- A `WHERE` bound on arrival time after an `ASOF` join on event time. DuckDB applies `WHERE` after `ASOF` has already picked a row.
- `LIMIT`, `OFFSET`, and `DISTINCT ON` steps that choose rows across examples. These are now `NOT ANALYZED`.
- Windows and aggregates inside the raw rows of a point-in-time `UNION ALL`.

### Added

- `LEAK001` reads `BETWEEN` and shifted ranges on event time, and ignores lower bounds, which never limit later arrivals.
- `LEAK001` covers scalar subqueries with unqualified columns, `COUNT(*)`, and subqueries nested in an expression.
- `LEAK002` covers aggregate windows without `ORDER BY`, and windows inside expressions.
- `LEAK003` covers totals joined with `USING`, grouped with `GROUP BY ALL`, or filtered on ordinary columns.
- Feature CTEs can be joined back to the examples table, not only to each other.
- Mistyped waivers are reported. Before, they were ignored in silence.
- An unexpected error in one file no longer stops a directory check.

### Validation

- The answer key scores **55 correct, 5 undecided, and 0 wrong** for `check`. `verify` still matches all 60 labels.
- A new test writes random queries in every supported shape and runs each one. It fails on any `NO FINDING` for a query that leaks.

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

[0.2.1]: https://github.com/AdityaSidham/cutline-sql-leakcheck/releases/tag/v0.2.1
[0.2.0]: https://github.com/AdityaSidham/cutline-sql-leakcheck/releases/tag/v0.2.0
