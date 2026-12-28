# sql-leakcheck

[![CI](https://github.com/AdityaSidham/cutline-sql-leakcheck/actions/workflows/ci.yml/badge.svg)](https://github.com/AdityaSidham/cutline-sql-leakcheck/actions/workflows/ci.yml)

Catch training-data SQL that uses rows which were **not knowable at prediction time**.

A customer buys something on Monday. The row reaches the warehouse on Wednesday. You build a training example for a prediction made on Tuesday:

```sql
LEFT JOIN purchases p
  ON p.user_id = e.user_id
  AND p.purchased_at <= e.predicted_at   -- looks right, and leaks
```

Monday is before Tuesday, so the purchase is counted. On Tuesday nobody could have seen it. The model trains on information it will never have in production, and its offline score is too good.

sql-leakcheck checks for this in two ways:

- **`verify`** runs your query on a DuckDB file, hides the rows that arrived after each cutoff, and shows which example changed. It needs data.
- **`check`** reads the SQL for joins, windows and aggregates that can use later-known rows. It needs no data.

## Try it

You need [uv](https://docs.astral.sh/uv/). This runs the demo without a clone:

```bash
uvx --from git+https://github.com/AdityaSidham/cutline-sql-leakcheck sql-leakcheck demo
```

Or from a clone:

```bash
git clone https://github.com/AdityaSidham/cutline-sql-leakcheck
cd cutline-sql-leakcheck
uv run sql-leakcheck demo
```

It runs five small queries through both checks: two missing or wrong bounds, one correct query, one bad fix, and one leak that changes which rows exist. To keep the files, run `uv run sql-leakcheck demo --dir demo-files` in the clone. Then:

```console
$ uv run sql-leakcheck verify demo-files/queries/02_late_arrival.sql --db demo-files/demo.duckdb
LEAK EXPOSED  spend
  example 1, cutoff 2024-01-02 09:00:00
  baseline: 60.0    with later-known purchases rows removed: 10.0
  source: purchases (reproduced alone), known by ingested_at
  affected: 1 of 2 tested examples (spend: 1)
  tested: 1 of 1 cutoff x 1 change
Notes:
  - Assumed knowable at the cutoff: training_examples columns user_id. A label among them would not be detected.
  - Value changes skipped: no raise_column configured, so leaks hidden by MAX() or MIN() were not tested.
  - Floats match within 1e-09 absolute or 1e-09 relative.
```

```console
$ uv run sql-leakcheck check demo-files/queries/02_late_arrival.sql
demo-files/queries/02_late_arrival.sql:11:1: LEAK001  purchases r
  the join to purchases is bounded on event time, but this source is known by ingested_at. A row that happened before the cutoff and arrived after it is still used. Add to ON: AND r.seen <= e.predicted_at
  trace: r.seen -> purchases.ingested_at
```

## Set up your project

Install the command once. It then works in any folder without `uv run`:

```bash
uv tool install git+https://github.com/AdityaSidham/cutline-sql-leakcheck
```

Put `leakcheck.yml` next to your queries, or in any folder above them:

```yaml
version: 1
examples:
  table: training_examples     # one row per prediction, without the label
  id: [example_id]
  cutoff: predicted_at         # what was knowable is decided at this moment
sources:
  purchases:
    event_time: purchased_at
    available_time: ingested_at
    known_by: available_time   # required: available_time or event_time
    raise_column: amount       # optional: a number that verify may raise
  country_codes:
    static: true               # no time column; never changed
tolerance: {absolute: 1e-9, relative: 1e-9}   # floats only
```

- A row was knowable if its `known_by` time is **at or before** the cutoff.
- `known_by` has no default. Choosing `event_time` assumes rows arrive instantly, and every report says so.
- Write tables outside the main schema as `schema.table`. If a name contains a dot, quote it: `'"daily.sales"'`.
- The cutoff and `known_by` columns must have the same type. A `DATE` is never compared with a `TIMESTAMP`.
- Your query must return the example ID, at least one feature, and exactly one row per example.

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Nothing found. For `verify` this includes sampled runs, and the coverage is printed |
| `1` | A leak: a reproduced one from `verify`, or `LEAK001` from `check` |
| `2` | Not fully checked: missing or repeated rows, an unstable query, an unsupported query, bad input, or a crash |

A leak wins over `2`. Add `--format json` for machine-readable output. It lists about 100 changed values at most, with `witnesses_total` and `affected_examples` giving the full counts.

## How `verify` works

1. It opens your database read-only and turns off file, network and extension access.
2. It runs the query, then runs it again, then with the source rows reversed and in two repeatable shuffled orders. If the results differ, the query is `INCONCLUSIVE`, and so are queries using `random()` or `now()`.
3. For each distinct cutoff, it hides the rows known only after it, one source at a time and then all together. Only the examples **with that cutoff** are compared.
4. With `raise_column`, it also raises later-known values above the maximum and lowers them below the minimum in separate runs. This can expose leaks hidden by `MAX()` or `MIN()`.
5. Every difference is run again before it is reported. A source is named only if changing it alone reproduces the difference.

Float changes smaller than the `tolerance` do not count as leaks, but they are never silent. A note counts those that look like rounding. If one is larger than rounding usually causes, the result is `INCONCLUSIVE`, unless you set a larger tolerance than the default.

By default it tests an even sample of up to 200 cutoffs. Use `--max-cutoffs all` to test every one.

## What `check` understands

| Rule | What it flags | How to fix it |
| --- | --- | --- |
| `LEAK001` | A join or scalar subquery can admit rows after the cutoff. Event time and inclusive date casts can admit late arrivals. | Limit the source's `known_by` time inside the join or subquery. |
| `LEAK002` | A window can read or rank later-known rows. For example, `LAG` with newest arrivals first can read from the future. | Bound the input by arrival time and partition by the complete example ID. |
| `LEAK003` | A feature was aggregated before the input rows were bounded by an example's cutoff. | Join and bound the input rows for each example, then aggregate. |

The checker recognizes inner and left joins, ASOF inequalities, chains of CTEs that select and rename columns, and separate feature CTEs joined on the complete example ID. It also handles simple scalar aggregates and latest-row subqueries, supported top-level `UNION ALL` branches, and windows whose arrival order or per-example input can be traced. Direct time bounds, relative `BETWEEN` ranges, integer interval offsets, and common truncations are supported.

The example ID must stay traceable. Dynamic offsets, unresolved window frames, and conditions whose effect on arrival time is unclear can produce `NOT ANALYZED`. `NO FINDING` covers the use of the source named in the report.

### Check a folder

```bash
uv run sql-leakcheck check features/
```

Directory checks recurse into subfolders, report errors per file, and print a summary. A finding sets exit code `1`. With zero findings, incomplete checks set exit code `2`. Use `--format json` for per-file results and summary counts.

### Waive a finding

Place a comment on the reported line or the line above it. Each waiver applies once and needs a reason.

```sql
-- leakcheck: ignore LEAK001 reason="The upstream snapshot is frozen at prediction time"
LEFT JOIN snapshots s ON s.customer_id = e.customer_id
```

Reports include waived findings with their reasons and list unused waivers. `verify` ignores waivers and still tests the query on rows.

## Limits

**A clean result is not proof that a query has no leak.** It means that these changes, on this data, exposed nothing.

- **Sampling** can miss leaks that affect few cutoffs.
- **Labels:** leave them out of the examples table. A label used as a feature is not detected. Each report lists the examples columns it assumed were knowable.
- **Overwritten rows:** a table that is updated in place cannot show what it held at an earlier cutoff. Use append-only sources.
- **Leaks between examples**, such as an average over all examples, are not detected, because the examples table is never changed.
- **Numeric extrema:** testing `MIN()` and `MAX()` requires a configured `raise_column` and replacement values within the column's type.
- **Row order:** the stability check tries a fixed set of row orders, so it can still miss unstable ties.
- **`check` can raise a false alarm** if a join is safe for a reason it cannot see, such as `p.snapshot_date = e.snapshot_date` on snapshots that always arrive in time. Run `verify` to settle it.
- **Time zone:** queries run in UTC. If your pipeline uses another time zone, casting a `TIMESTAMPTZ` to a date can give a different day there.
- **Database objects:** a query that uses macros or custom types saved in your database does not run. If a table is really a view that uses `now()`, that is not noticed.
- **DuckDB SQL only.** The DuckDB and sqlglot versions are capped, because the checks depend on their details.

## Development

```bash
uv sync
uv run pytest -n auto
uv run python tests/answer_key.py
uv run ruff check && uv run mypy
```

The 60-query DuckDB answer key reports development and evaluation scores separately. CI requires at least 45 correct static decisions, zero wrong answers, and verifier agreement with every label. These authored fixtures measure coverage of selected query shapes. The tests also include generated queries and random databases with planted leaks.

Next steps are in [docs/ROADMAP.md](docs/ROADMAP.md). MIT licence.
