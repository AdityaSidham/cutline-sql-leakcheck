<a id="readme-top"></a>

<div align="center">

<a href="#getting-started"><img src=".github/readme/banner.jpg" alt="sql-leakcheck by Aditya Sidham. Catch future data in training-data SQL. A row of receipts sits on a desk, with one receipt past the prediction cutoff." width="100%"></a>

<br>

![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white&labelColor=0D1424)
![DuckDB](https://img.shields.io/badge/DuckDB-2.0-FFF000?style=flat-square&logo=duckdb&logoColor=FFF000&labelColor=0D1424)
![sqlglot](https://img.shields.io/badge/sqlglot-30-F3A86B?style=flat-square&labelColor=0D1424)
[![CI](https://img.shields.io/github/actions/workflow/status/AdityaSidham/cutline-sql-leakcheck/ci.yml?branch=main&style=flat-square&label=CI&labelColor=0D1424)](https://github.com/AdityaSidham/cutline-sql-leakcheck/actions/workflows/ci.yml)
[![MIT license](https://img.shields.io/badge/License-MIT-ECE9E1?style=flat-square&labelColor=0D1424)](LICENSE)

**[See it](#screens)** &nbsp;|&nbsp; **[Architecture](#architecture)** &nbsp;|&nbsp; **[Rules](#checker-rules)** &nbsp;|&nbsp; **[Run it](#getting-started)** &nbsp;|&nbsp; **[Limits](#limits)** &nbsp;|&nbsp; **[v0.2.1](https://github.com/AdityaSidham/cutline-sql-leakcheck/releases/tag/v0.2.1)**

</div>

<br>

A customer buys something on Monday. The warehouse sees it on Wednesday. A model making a prediction on Tuesday should have zero spend from that purchase, even if the SQL checks that the purchase date is before Tuesday. **sql-leakcheck catches training features that use data the model couldn’t have known yet.**

`check` reads SQL for risky joins, windows, and aggregates. `verify` reruns the query on DuckDB with later-known data changed and reports which training examples moved.

| **55** | **5** | **0** | **60 / 60** |
|:---:|:---:|:---:|:---:|
| correct static decisions | undecided | wrong | labels matched by `verify` |

<sub>v0.2.1 results on the project's 60 labeled DuckDB queries. This corpus measures coverage of selected SQL patterns.</sub>

<details>
<summary><b>Table of contents</b></summary>

<br>

- [Screens](#screens)
- [Features](#features)
- [Architecture](#architecture)
- [Checker rules](#checker-rules)
- [Requirements](#requirements)
- [Getting started](#getting-started)
- [Configuration](#configuration)
- [CLI reference](#cli-reference)
- [Limits](#limits)
- [Project structure](#project-structure)
- [Tech stack](#tech-stack)
- [Development](#development)
- [Roadmap](#roadmap)
- [Author](#author)

</details>

## Screens

<p align="center">
  <img src=".github/readme/screens.jpg" alt="Two sql-leakcheck demo sessions. The late-arrival query triggers LEAK001 and changes spend from 60 to 10. The corrected query returns NO FINDING and the verifier reproduces no leak." width="100%">
</p>

In the first run, bounding purchases by when they happened admits a row that arrived after the prediction. In the second run, bounding by when the warehouse saw each row removes the leak and keeps the examples with no history.

<details>
<summary>Full-size terminal captures</summary>

<br>

| Late purchase arrives after the cutoff | Query bounded by arrival time |
|---|---|
| [![Late-arrival CLI output](.github/readme/late-arrival.png)](.github/readme/late-arrival.png) | [![Corrected CLI output](.github/readme/corrected.png)](.github/readme/corrected.png) |

</details>

<p align="right"><a href="#readme-top">Back to top</a></p>

## Features

| Feature | What it does |
|---|---|
| **SQL checker** | Traces supported inner, left, and ASOF joins, renamed columns across CTEs, feature CTEs joined back to the examples, scalar subqueries, and top-level `UNION ALL` branches. |
| **Time bounds** | Reads direct comparisons, relative `BETWEEN` ranges, literal interval offsets, and common truncations. |
| **DuckDB verifier** | Replays each cutoff with later-known rows removed. With `raise_column` configured, it also perturbs values in both directions to expose leaks masked by `MAX()` or `MIN()`. |
| **Stability checks** | Runs the original query in reversed and repeatably shuffled row order and flags results that depend on tie ordering. |
| **Directory checks** | Checks a tree of SQL files, reports errors per file, and returns a summary in text or JSON. |
| **Inline waivers** | Records the required reason when one specific finding is waived. Unused and mistyped waivers are reported. |

## Architecture

```mermaid
flowchart TB
    SQL[Feature SQL] --> Check[check: parse and trace]
    SQL --> Verify[verify: run in DuckDB]
    Config[Known-by clocks and example IDs] --> Check
    Config --> Verify
    Check --> Rules[Apply temporal rules]
    Rules --> Static[Findings and undecided uses]
    DB[(Read-only DuckDB file)] --> Verify
    Verify --> Stable[Check row coverage and result stability]
    Stable --> Trials[Change later-known rows per cutoff]
    Trials --> Witness[Reproduce changed values or missing examples]
```

- `check` uses SQLGlot to trace the arrival clock and preserve example identity across supported SQL scopes.
- `verify` checks the result contract, then changes one timed source at a time and all together. For each cutoff it compares only examples with that cutoff. It repeats differences before reporting them and names a source when changing that source alone reproduces the result.
- The verifier attaches the DuckDB file read-only and disables file, network, and extension access for the query.

<p align="right"><a href="#readme-top">Back to top</a></p>

## Checker rules

| Rule | What it flags | How to fix it |
|---|---|---|
| **`LEAK001`** | A join or scalar subquery can read rows that were known after the cutoff. Filtering on purchase time or an inclusive date cast can admit late arrivals. | Bind the configured `known_by` clock to the example cutoff within the join or subquery. |
| **`LEAK002`** | A window can read or rank later-known rows. For example, `LAG` with newest arrivals first can look ahead in time, and `SUM(...) OVER (PARTITION BY ...)` without an order reads every row. | Filter to rows known at prediction time before applying the window, then partition by the full example ID. |
| **`LEAK003`** | A source aggregate can contain later-known rows because its inputs were grouped before applying the example cutoff. | Join and filter the source inputs per example, then aggregate. |

For example, the first predicate below filters on when the customer paid. The second uses when the warehouse could see the row.

```sql
-- LEAK001
AND p.purchased_at <= e.predicted_at

-- Arrival bound
AND p.ingested_at <= e.predicted_at
```

`NO FINDING` covers the reported use of a source. The checker returns `NOT ANALYZED` when it cannot trace the example ID, cutoff, or window behavior. That includes steps that choose rows across examples, such as `LIMIT` inside a CTE. Run `verify` on those queries.

## Requirements

- Python 3.11 or later and [uv](https://docs.astral.sh/uv/).
- A DuckDB file with an examples table and any time-based source tables when running `verify`. `check` uses SQL and a config file.

## Getting started

### Try the demo from the release tag

```bash
uvx --from git+https://github.com/AdityaSidham/cutline-sql-leakcheck@v0.2.1 sql-leakcheck demo
```

### Clone and run

```bash
git clone https://github.com/AdityaSidham/cutline-sql-leakcheck.git
cd cutline-sql-leakcheck
git switch --detach v0.2.1
uv sync --locked
uv run sql-leakcheck demo --dir demo-files

uv run sql-leakcheck check demo-files/queries/02_late_arrival.sql
uv run sql-leakcheck verify demo-files/queries/02_late_arrival.sql --db demo-files/demo.duckdb
```

The demo covers two leaky queries, a corrected query, a query that drops examples without history, and a leak that changes which examples appear in the output.

### Install the command

```bash
uv tool install git+https://github.com/AdityaSidham/cutline-sql-leakcheck@v0.2.1
```

## Configuration

Put `leakcheck.yml` next to your queries or in a parent folder. Use `--config` to choose a different file.

```yaml
version: 1
examples:
  table: training_examples
  id: [example_id]
  cutoff: predicted_at
sources:
  purchases:
    event_time: purchased_at
    available_time: ingested_at
    known_by: available_time
    raise_column: amount
  country_codes:
    static: true
tolerance: {absolute: 1e-9, relative: 1e-9}
```

| Setting | What it controls |
|---|---|
| `examples.id` | One or more columns that identify an example. The query must return those columns, at least one feature, and exactly one row per example. |
| `examples.cutoff` | The prediction time. Its type must match each timed source's `known_by` column. |
| `known_by` | Required for a timed source. Choose `available_time` for the arrival timestamp or `event_time` when the event is immediately available. Rows are knowable at or before the cutoff. |
| `raise_column` | Optional numeric column the verifier can raise above the maximum and lower below the minimum in separate trials. |
| `static` | Declares a source that stays fixed during verification. |
| `tolerance` | Absolute and relative tolerances for floating-point values. The verifier notes changes below tolerance and may report `INCONCLUSIVE` when they exceed ordinary rounding. |

Use `schema.table` outside the default schema. Quote an identifier containing a literal dot, for example `'"daily.sales"'`. Keep labels out of the examples table.

<p align="right"><a href="#readme-top">Back to top</a></p>

## CLI reference

| Command | What it does |
|---|---|
| `sql-leakcheck check features/query.sql` | Check one SQL file. |
| `sql-leakcheck check features/` | Check SQL files recursively and summarize results. |
| `sql-leakcheck verify features/query.sql --db data.duckdb` | Rerun one query against a DuckDB database. |
| `sql-leakcheck demo --dir demo-files` | Run both checks on five examples and keep the demo files. |

Add `--format json` to `check` or `verify` for machine-readable output. Verification samples up to 200 cutoffs by default. Set `--max-cutoffs all` to use every cutoff. JSON includes a bounded witness list and full totals.

| Exit code | Meaning |
|:---:|---|
| `0` | No unwaived finding, or no leak exposed in the tested data. |
| `1` | An unwaived checker finding or a reproduced leak. Takes precedence when a directory also has incomplete checks. |
| `2` | Incomplete check, invalid input, unstable result, or row coverage error. |

### Waivers

Place the comment on the reported line or the line above. A waiver applies once and requires a reason.

```sql
-- leakcheck: ignore LEAK001 reason="The upstream snapshot is frozen at prediction time"
LEFT JOIN snapshots s ON s.customer_id = e.customer_id
```

Reports include waived findings with their reasons, unused waivers, and comments that look like a waiver but could not be understood. `verify` runs independently of the comments.

## Limits

Verification coverage applies to the rows, cutoffs, and changes tested. Sampling can miss rare leaks, and the fixed row orders can miss some unstable ties.

- Use append-only source histories. A current table that overwrote old values cannot represent the earlier row state.
- Verification keeps the examples table fixed, so labels inside it and leakage between examples are outside its coverage.
- `MIN()` and `MAX()` probes need a configured numeric `raise_column` and representable replacement values.
- Static findings are limited by the SQL and the source clocks. A snapshot convention that exists outside the SQL can produce a false alarm.
- Queries use DuckDB SQL and UTC. Database macros, custom types, and volatile behavior hidden inside views have limited coverage.

## Project structure

```text
cutline-sql-leakcheck/
├── src/sql_leakcheck/
│   ├── static_rule.py      SQL scopes, lineage, and static findings
│   ├── window_rule.py      time direction and window frames
│   ├── verify.py           cutoff trials and leak witnesses
│   └── demo/               five reproducible queries
├── tests/
│   ├── answer_key.py       60 labeled DuckDB queries and scoring
│   └── generated.py        random queries, judged by running them
├── .github/
│   ├── readme/             banner, social preview, and CLI captures
│   └── workflows/ci.yml    Python 3.11, 3.12, and 3.13
└── CHANGELOG.md
```

## Tech stack

| Layer | Choice |
|---|---|
| CLI and reports | Python, argparse, text and JSON |
| Query parser | SQLGlot |
| Query execution | DuckDB |
| Configuration | YAML, Pydantic |
| Verification | pytest, Hypothesis, GitHub Actions |

## Development

```bash
uv sync --locked
uv run ruff check
uv run ruff format --check
uv run mypy
uv run pytest -n auto
uv run python tests/answer_key.py
```

CI requires 45 or more correct static decisions, zero wrong answers, and verifier agreement with every label. The test suite also writes random queries in every supported shape and runs each one, so a `NO FINDING` on a query that leaks fails the build.

## Roadmap

- [x] Point-in-time join, subquery, window, and aggregate checks
- [x] DuckDB reruns with row removal, numeric probes, and stability checks
- [x] Directory checks, inline waivers, and the 60-query answer key
- [ ] SARIF reports and a reusable GitHub Action
- [ ] Evaluate coverage on SQL from real feature-engineering projects

See the [changelog](CHANGELOG.md), [roadmap](docs/ROADMAP.md), and [MIT license](LICENSE).

<p align="right"><a href="#readme-top">Back to top</a></p>

## Author

**Aditya Sidham**, applied AI, iOS, and backend engineer in Los Angeles.

[![Website](https://img.shields.io/badge/adityasidham.site-7C93FF?style=for-the-badge&labelColor=0D1424)](https://adityasidham.site)
[![LinkedIn](https://img.shields.io/badge/LinkedIn-0A66C2?style=for-the-badge&logo=linkedin&logoColor=white)](https://www.linkedin.com/in/adityasidham/)
[![GitHub](https://img.shields.io/badge/More%20projects-181717?style=for-the-badge&logo=github&logoColor=white)](https://github.com/AdityaSidham)

Found a wrong checker result? [Open an issue](https://github.com/AdityaSidham/cutline-sql-leakcheck/issues/new/choose).
