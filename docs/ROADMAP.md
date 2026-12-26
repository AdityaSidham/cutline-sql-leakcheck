# Roadmap

v0.1 does two things: reproduce a leak on real rows, and flag a join with no bound on arrival time. Everything below was left out on purpose.

## Next

| Item | What it needs first |
|---|---|
| Lower values as well as raising them | Exposes leaks hidden behind `MIN()`. Same safeguards as raising |
| More shuffled orders in the stability check | Catches ties that forward and reversed runs both miss |
| `BETWEEN` and date arithmetic in `check` | Rules for which intervals still end at or before the cutoff |
| Window rules | See the note on `LAG` below |
| Waivers | An inline comment with a reason, listed in every report |
| SARIF output and a GitHub Action | Stable rule IDs and JSON schema |

## Later

- **Automatic fixes.** A fix must be shown to remove the leak *and* keep every example that has no history. Moving a bound into `WHERE` fails the second test.
- **Other dialects.** The verifier runs DuckDB, so a query for another engine would need a trustworthy translation.
- **dbt projects.**
- **Leaks between examples.** These need changes to the examples table, which v0.1 never touches.

## Notes for whoever builds these

- `LAG()` looks at the *previous row in the window's order*. With `ORDER BY ts DESC` that row is later in time, so a rule that trusts `LAG` and flags `LEAD` is wrong in both directions. The sort direction has to be part of the rule.
- A composite GitHub Action must have its `action.yml` at the repository root to be used as `owner/repo@v1`. Under `.github/` it is not found that way.
- sqlglot gives joins no position. Lines and columns come from character offsets; see `source.py`.
- DuckDB runs with one thread. With four, two identical runs could return different results, even with insertion order preserved.
