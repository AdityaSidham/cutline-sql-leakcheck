"""Score the static checker and verify labels against a fixed DuckDB dataset."""

import argparse
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from sql_leakcheck.config import parse_config
from sql_leakcheck.models import EXIT_LEAK, EXIT_NOT_CHECKED, LeakcheckError, VerifyVerdict
from sql_leakcheck.static_rule import check
from sql_leakcheck.verify import verify

SETUP = """
CREATE TABLE ex AS SELECT * FROM (VALUES
  (1, 1, TIMESTAMP '2024-01-02 09:00'),
  (2, 2, TIMESTAMP '2024-01-02 09:00'),
  (3, 1, TIMESTAMP '2024-01-05 09:00')
) v(id, customer, cut);
CREATE TABLE p AS SELECT * FROM (VALUES
  (1, 10, TIMESTAMP '2023-12-29', TIMESTAMP '2023-12-29'),
  (1, 4, TIMESTAMP '2023-12-30', TIMESTAMP '2024-01-01'),
  (1, 50, TIMESTAMP '2024-01-01', TIMESTAMP '2024-01-02 10:00'),
  (2, 70, TIMESTAMP '2024-01-04 12:00', TIMESTAMP '2024-01-04 13:00'),
  (1, 65, TIMESTAMP '2024-01-03', TIMESTAMP '2024-01-05 10:00'),
  (1, 100, TIMESTAMP '2024-01-06', TIMESTAMP '2024-01-06')
) v(customer, amount, made, seen);
"""
CONFIG = """
version: 1
examples: {table: ex, id: id, cutoff: cut}
sources:
  p:
    event_time: made
    available_time: seen
    known_by: available_time
"""


@dataclass(frozen=True)
class Case:
    name: str
    leaks: bool
    query: str
    change_values: bool = False


def feature(bound: str = "", value: str = "sum(p.amount)") -> str:
    on = f" AND {bound}" if bound else ""
    return (
        f"SELECT e.id, {value} AS v FROM ex e LEFT JOIN p "
        f"ON p.customer = e.customer{on} GROUP BY e.id"
    )


def scalar(bound: str = "") -> str:
    on = f" AND {bound}" if bound else ""
    return (
        "SELECT e.id, (SELECT p.amount FROM p "
        f"WHERE p.customer = e.customer{on} ORDER BY p.seen DESC LIMIT 1) AS v FROM ex e"
    )


def asof(comparison: str) -> str:
    return (
        "SELECT e.id, p.amount AS v FROM ex e ASOF LEFT JOIN p "
        f"ON p.customer = e.customer AND {comparison}"
    )


def ranked(bound: str = "") -> str:
    on = f" AND {bound}" if bound else ""
    return (
        "SELECT e.id, p.amount AS v FROM ex e LEFT JOIN p "
        f"ON p.customer = e.customer{on} "
        "QUALIFY row_number() OVER (PARTITION BY e.id ORDER BY p.seen DESC) = 1"
    )


def window(
    ascending: bool,
    expression: str = "lag(amount IGNORE NULLS)",
    clock: str = "seen",
    frame: str = "",
) -> str:
    order = "ASC" if ascending else "DESC"
    return f"""
WITH points AS (
  SELECT customer, {clock} AS t, amount, false AS prediction, NULL::INTEGER AS id FROM p
  UNION ALL
  SELECT customer, cut, NULL::INTEGER, true, id FROM ex
), features AS (
  SELECT *, {expression} OVER (PARTITION BY customer ORDER BY t {order}{frame}) AS v
  FROM points
)
SELECT id, v FROM features WHERE prediction
"""


def preaggregate(bound: str = "", aggregate: str = "avg(amount)", having: str = "") -> str:
    on = f" AND {bound}" if bound else ""
    return (
        f"WITH totals AS (SELECT customer, {aggregate} AS v, max(seen) AS last_seen "
        f"FROM p GROUP BY customer{having}) "
        f"SELECT e.id, totals.v FROM ex e LEFT JOIN totals "
        f"ON totals.customer = e.customer{on}"
    )


def chained(
    bound: str = "", projection: str = "customer, value, arrived AS t, happened AS evt"
) -> str:
    on = f" AND {bound}" if bound else ""
    return (
        "WITH a AS (SELECT customer, amount AS value, seen AS arrived, made AS happened FROM p), "
        f"b AS (SELECT {projection} FROM a), c AS (SELECT * FROM b) "
        "SELECT e.id, sum(c.value) AS v FROM ex e "
        f"LEFT JOIN c ON e.customer = c.customer{on} GROUP BY e.id"
    )


def separate_features(second_bound: str) -> str:
    first = feature("p.seen <= e.cut")
    second = feature(second_bound, "count(p.amount)")
    return (
        f"WITH a AS ({first}), b AS ({second}) "
        "SELECT a.id, a.v AS spend, b.v AS purchases FROM a LEFT JOIN b ON b.id = a.id"
    )


def scalar_sum(bound: str) -> str:
    return (
        "SELECT e.id, (SELECT sum(p.amount) FROM p "
        f"WHERE p.customer = e.customer AND {bound}) AS v FROM ex e"
    )


def union(first_bound: str, second_bound: str | None) -> str:
    def branch(bound: str, where: str) -> str:
        return feature(bound).replace(" GROUP BY", f" WHERE e.id {where} GROUP BY")

    first = branch(first_bound, "< 3")
    second = (
        "SELECT id, NULL AS v FROM ex WHERE id = 3"
        if second_bound is None
        else branch(second_bound, "= 3")
    )
    return f"{first} UNION ALL {second}"


def bounded_window(expression: str) -> str:
    return (
        f"WITH w AS (SELECT e.id, {expression} AS v FROM ex e LEFT JOIN p "
        "ON p.customer = e.customer AND p.seen <= e.cut) "
        "SELECT id, max(v) AS v FROM w GROUP BY id"
    )


def source_window(function: str, direction: str) -> str:
    return (
        "WITH history AS (SELECT p.customer, p.seen, p.made, "
        f"{function}(p.amount) OVER (PARTITION BY p.customer ORDER BY p.seen {direction}) AS v "
        "FROM p) SELECT e.id, sum(h.v) AS v FROM ex e LEFT JOIN history h "
        "ON h.customer = e.customer AND h.seen <= e.cut GROUP BY e.id"
    )


CASES = (
    Case("join missing arrival bound", True, feature()),
    Case("join inclusive arrival bound", False, feature("p.seen <= e.cut")),
    Case("join strict arrival bound", False, feature("p.seen < e.cut")),
    Case("event time misses late arrivals", True, feature("p.made <= e.cut")),
    Case("bounded lookback", False, feature("p.seen BETWEEN e.cut - INTERVAL 30 DAY AND e.cut")),
    Case(
        "subtract positive interval from cutoff", False, feature("p.seen <= e.cut - INTERVAL 1 DAY")
    ),
    Case(
        "subtract negative interval from cutoff",
        True,
        feature("p.seen <= e.cut - INTERVAL '-1 day'"),
    ),
    Case("truncate cutoff to month", False, feature("p.seen <= date_trunc('month', e.cut)")),
    Case("strict date comparison", False, feature("p.seen::DATE < e.cut::DATE")),
    Case("inclusive date comparison", True, feature("p.seen::DATE <= e.cut::DATE")),
    Case("subtract interval from arrival", True, feature("p.seen - INTERVAL 1 DAY <= e.cut")),
    Case("future range", True, feature("p.seen BETWEEN e.cut AND e.cut + INTERVAL 7 DAY")),
    Case("minimum masks late arrivals", True, feature("p.customer = 1", "min(p.amount)"), True),
    Case("bounded minimum", False, feature("p.seen <= e.cut", "min(p.amount)"), True),
    Case("unbounded scalar latest row", True, scalar()),
    Case("bounded scalar latest row", False, scalar("p.seen <= e.cut")),
    Case("ASOF by event time", True, asof("e.cut >= p.made")),
    Case("ASOF by arrival time", False, asof("e.cut >= p.seen")),
    Case("unbounded row_number", True, ranked()),
    Case("bounded row_number", False, ranked("p.seen <= e.cut")),
    Case("LAG over ascending arrival time", False, window(ascending=True)),
    Case("LAG over descending arrival time", True, window(ascending=False)),
    Case("join after unbounded aggregate", True, preaggregate()),
    Case("bound applied to precomputed aggregate", True, preaggregate("totals.last_seen <= e.cut")),
    Case("source LAG in ascending arrival order", False, source_window("lag", "ASC")),
    Case("source LAG in descending arrival order", True, source_window("lag", "DESC")),
    Case("dynamic positive lookback", False, feature("p.seen <= e.cut - e.id * INTERVAL 1 DAY")),
    Case("negated strict comparison", False, feature("NOT (p.seen > e.cut)")),
    Case(
        "filter within aggregate",
        False,
        feature(value="sum(p.amount) FILTER (WHERE p.seen <= e.cut)"),
    ),
    Case("disjunction of two valid bounds", False, feature("(p.seen <= e.cut OR p.seen < e.cut)")),
    Case("renamed clock across three CTEs", False, chained("c.t <= e.cut")),
    Case("renamed event clock across three CTEs", True, chained("c.evt <= e.cut")),
    Case("missing bound across three CTEs", True, chained()),
    Case("star preserves lineage between projections", False, chained("c.arrived < e.cut", "*")),
    Case("feature CTEs joined by example ID", False, separate_features("p.seen <= e.cut")),
    Case("unbounded feature CTE joined by example ID", True, separate_features("")),
    Case("correlated sum bounded by arrival", False, scalar_sum("p.seen <= e.cut")),
    Case("correlated sum bounded by event time", True, scalar_sum("p.made <= e.cut")),
    Case("correlated latest row with reversed bound", False, scalar("e.cut > p.seen")),
    Case(
        "uncorrelated latest row",
        True,
        "SELECT e.id, (SELECT amount FROM p ORDER BY seen DESC LIMIT 1) AS v FROM ex e",
    ),
    Case("strict ASOF on arrival", False, asof("e.cut > p.seen")),
    Case("strict ASOF on event time", True, asof("e.cut > p.made")),
    Case("UNION ALL with two cutoff bounds", False, union("p.seen <= e.cut", "p.seen < e.cut")),
    Case("UNION ALL with an unbounded second branch", True, union("p.seen <= e.cut", "")),
    Case("UNION ALL with both branches unbounded", True, union("", "")),
    Case("UNION ALL with a branch reading examples only", False, union("p.seen <= e.cut", None)),
    Case("LEAD over ascending arrival time", True, window(True, "lead(amount IGNORE NULLS)")),
    Case("LEAD over descending arrival time", False, window(False, "lead(amount IGNORE NULLS)")),
    Case("LAG over ascending event time", True, window(True, clock="made")),
    Case(
        "following frame reaches a later arrival",
        True,
        window(True, "max(amount)", frame=" ROWS BETWEEN CURRENT ROW AND 1 FOLLOWING"),
    ),
    Case(
        "running sum in ascending arrival order",
        False,
        window(True, "sum(amount)", frame=" ROWS UNBOUNDED PRECEDING"),
    ),
    Case(
        "running sum in descending arrival order",
        True,
        window(False, "sum(amount)", frame=" ROWS UNBOUNDED PRECEDING"),
    ),
    Case("rank in descending arrival order", True, window(False, "rank()")),
    Case("rank in ascending arrival order", False, window(True, "rank()")),
    Case(
        "LEAD within one bounded example",
        False,
        bounded_window("lead(p.amount) OVER (PARTITION BY e.id ORDER BY p.seen)"),
    ),
    Case(
        "running sum within one bounded example",
        False,
        bounded_window(
            "sum(p.amount) OVER (PARTITION BY e.id ORDER BY p.seen ROWS UNBOUNDED PRECEDING)"
        ),
    ),
    Case("join after unbounded sum", True, preaggregate(aggregate="sum(amount)")),
    Case("source LEAD in ascending arrival order", True, source_window("lead", "ASC")),
    Case(
        "HAVING and latest-date bound after aggregation",
        True,
        preaggregate("totals.last_seen <= e.cut", "count(*)", " HAVING count(*) > 0"),
    ),
    Case("source LEAD in descending arrival order", False, source_window("lead", "DESC")),
)


# The evaluation cases use the same authored fixtures and are scored separately from development.
EVALUATION = frozenset(
    {
        "join strict arrival bound",
        "subtract negative interval from cutoff",
        "inclusive date comparison",
        "unbounded scalar latest row",
        "bounded row_number",
        "LAG over descending arrival time",
        "dynamic positive lookback",
        "star preserves lineage between projections",
        "unbounded feature CTE joined by example ID",
        "correlated latest row with reversed bound",
        "strict ASOF on event time",
        "UNION ALL with a branch reading examples only",
        "rank in descending arrival order",
        "running sum within one bounded example",
        "HAVING and latest-date bound after aggregation",
    }
)
MINIMUM_CORRECT = 45


def score(database: Path, *, labels_only: bool = False) -> int:
    development: Counter[str] = Counter()
    evaluation: Counter[str] = Counter()
    verifier_mismatches = 0
    config = parse_config(CONFIG)
    numeric_config = parse_config(CONFIG + "    raise_column: amount\n")
    for case in CASES:
        settings = numeric_config if case.change_values else config
        expected = VerifyVerdict.LEAK_EXPOSED if case.leaks else VerifyVerdict.NO_LEAK_EXPOSED
        verified = verify(case.query, database, settings, max_cutoffs=None)
        if verified.verdict is not expected:
            verifier_mismatches += 1
            print(f"verify mismatch for {case.name}: expected {expected}, got {verified.verdict}")

        if labels_only:
            continue
        group = evaluation if case.name in EVALUATION else development
        try:
            static = check(case.query, settings)
        except LeakcheckError as error:
            group["wrong"] += 1
            print(f"check error for {case.name}: {error}")
            continue
        if not static.joins:
            group["wrong"] += 1
            print(f"check returned no join results for {case.name}")
        elif static.exit_code == EXIT_NOT_CHECKED:
            group["undecided"] += 1
        elif (static.exit_code == EXIT_LEAK) == case.leaks:
            group["correct"] += 1
        else:
            group["wrong"] += 1
            print(
                f"wrong check verdict for {case.name}: {', '.join(j.verdict for j in static.joins)}"
            )

    total = development + evaluation
    if not labels_only:
        for label, counts in (
            ("development", development),
            ("evaluation", evaluation),
            ("total", total),
        ):
            print(
                f"check {label} ({counts.total()} cases): {counts['correct']} correct, "
                f"{counts['undecided']} undecided, {counts['wrong']} wrong"
            )
        if total["correct"] < MINIMUM_CORRECT:
            print(f"check must decide at least {MINIMUM_CORRECT} cases correctly")
    print(f"verify ({len(CASES)} cases): {len(CASES) - verifier_mismatches} matched labels")
    return int(
        bool(
            verifier_mismatches
            or (not labels_only and (total["wrong"] or total["correct"] < MINIMUM_CORRECT))
        )
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--labels-only", action="store_true", help="validate labels before scoring")
    args = parser.parse_args()
    assert (
        len(CASES)
        == len({case.name for case in CASES})
        == len({case.query for case in CASES})
        == 60
    )
    assert len(EVALUATION) == 15
    assert {case.name for case in CASES} >= EVALUATION
    with TemporaryDirectory(prefix="leakcheck-answer-key-") as folder:
        database = Path(folder) / "answer-key.duckdb"
        with duckdb.connect(str(database), config={"threads": "1"}) as connection:
            connection.execute(SETUP)
        return score(database, labels_only=args.labels_only)


if __name__ == "__main__":
    raise SystemExit(main())
