# Roadmap

## Next

- SARIF output and a GitHub Action.
- Evaluate the checker on SQL from real feature-engineering projects.

## Later

- **Automatic fixes.** A fix must be shown to remove the leak *and* keep every example that has no history. Moving a bound into `WHERE` fails the second test.
- **Other dialects.** The verifier runs DuckDB, so a query for another engine would need a trustworthy translation.
- **dbt projects.**
- **Leaks between examples.** These need changes to the examples table, which the verifier never changes.

## Notes for whoever builds these

- `LAG()` looks at the *previous row in the window's order*. With `ORDER BY ts DESC` that row is later in time, so a rule that trusts `LAG` and flags `LEAD` is wrong in both directions. The sort direction has to be part of the rule.
- A composite GitHub Action must have its `action.yml` at the repository root to be used as `owner/repo@v1`. Under `.github/` it is not found that way.
- sqlglot gives joins no position. Lines and columns come from character offsets; see `source.py`.
- DuckDB runs with one thread. With four, two identical runs could return different results, even with insertion order preserved.
