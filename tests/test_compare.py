import math

import pytest
from conftest import SAFE, TABLES, Check, P, T, seen

from sql_leakcheck.compare import same_value
from sql_leakcheck.config import Tolerance
from sql_leakcheck.models import LeakcheckError, VerifyVerdict

EXACT = Tolerance(absolute=0, relative=0)
NAN, INF = math.nan, math.inf


@pytest.mark.parametrize(
    ("left", "right", "same"),
    [
        (1, 1, True),
        (10**30, 10**30 + 1, False),
        (None, None, True),
        (None, 0, False),
        (0.0, None, False),
        (NAN, NAN, True),
        (NAN, 1.0, False),
        (INF, INF, True),
        (INF, -INF, False),
        (INF, 1e308, False),
        (1e15, 1e15 * (1 + 1e-12), True),
        (1e15, 1e15 * (1 + 1e-6), False),
        (0.0, 1e-12, True),
        (0.0, 1e-6, False),
        ("a", "a", True),
        ("1", 1, False),
        ([1.0, 2.0], [1.0, 2.0 + 1e-12], True),
        ([1.0], [1.0, 2.0], False),
        ({"a": NAN}, {"a": NAN}, True),
        ({"a": 1.0}, {"b": 1.0}, False),
    ],
)
def test_same_value(left: object, right: object, same: bool) -> None:
    assert same_value(left, right, Tolerance()) is same


def test_zero_tolerance_is_exact() -> None:
    assert not same_value(1.0, 1.0 + 1e-15, EXACT)


@pytest.mark.parametrize(
    ("query", "verdict", "message"),
    [
        ("SELECT id, 1 AS v FROM ex WHERE id < 3", "ROW COVERAGE ERROR", "1 example(s) have no output row: 3"),
        ("SELECT id, 1 AS v FROM ex WHERE false", "ROW COVERAGE ERROR", "3 example(s)"),
        ("SELECT id, 1 AS v FROM ex UNION ALL SELECT 1, 1", "INVALID COMPARISON", "more than once in the output: 1"),
        ("SELECT id, 1 AS v FROM ex UNION ALL SELECT 9, 1", "INVALID COMPARISON", "not in the examples table: 9"),
        ("SELECT id, 1 AS v FROM ex UNION ALL SELECT NULL, 1", "INVALID COMPARISON", "missing example ID"),
        ("SELECT 1 AS v FROM ex", "INVALID COMPARISON", "no column 'id'"),
        ("SELECT id FROM ex", "INVALID COMPARISON", "no feature columns"),
        ("SELECT id, cut FROM ex", "INVALID COMPARISON", "no feature columns"),
        ("SELECT id, u, u AS U FROM ex", "INVALID COMPARISON", "more than one column named u"),
        ("SELECT id::VARCHAR AS id, 1 AS v FROM ex", "INVALID COMPARISON", "id' is VARCHAR"),
    ],
)  # fmt: skip
def test_baseline_contract(run: Check, query: str, verdict: str, message: str) -> None:
    result = run(query)
    assert result.verdict == verdict
    assert result.exit_code == 2
    assert message in result.problems[0].reason


def test_wider_integer_ids_are_fine(run: Check) -> None:
    assert run(SAFE.replace("SELECT e.id,", "SELECT e.id::BIGINT AS ID,")).exit_code == 0


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("(2, 2, TIMESTAMP", "(1, 2, TIMESTAMP", "more than once in 'ex'"),
        ("(2, 2, TIMESTAMP", "(NULL, 2, TIMESTAMP", "missing example ID"),
        (f"(2, 2, TIMESTAMP '{T}')", "(2, 2, NULL)", "missing cut"),
        ("v(id, u, cut)", "v(id, u, cut) WHERE false", "has no rows"),
    ],
)
def test_bad_examples_table(run: Check, old: str, new: str, message: str) -> None:
    assert old in TABLES
    with pytest.raises(LeakcheckError, match=message):
        run(SAFE, sql=TABLES.replace(old, new, 1))


# In a changed run, only examples at the tested cutoff are compared.
VANISH = "SELECT e.id, 1 AS v FROM ex e WHERE EXISTS (SELECT 1 FROM p WHERE p.u = e.u)"


def test_disappearing_row_is_a_membership_witness(run: Check) -> None:
    result = run(VANISH)
    assert result.verdict is VerifyVerdict.LEAK_EXPOSED
    assert seen(result) == {("2", None)}


@pytest.mark.parametrize(
    ("extra", "message"),
    [("e.id", "more than once"), ("99", "not in the examples table: 99"), ("NULL", "missing")],
)
def test_bad_ids_in_a_changed_run_are_invalid(run: Check, extra: str, message: str) -> None:
    query = (
        "SELECT id, 1 AS v FROM ex UNION ALL "
        f"SELECT {extra}, 1 FROM ex e WHERE e.id = 1 AND (SELECT count(*) FROM p) < 4"
    )
    result = run(query)
    assert result.verdict is VerifyVerdict.INVALID_COMPARISON
    assert result.exit_code == 2
    assert message in result.problems[0].reason
    assert "later-known p rows removed" in result.problems[0].reason


@pytest.mark.parametrize(
    "value",
    [
        "sum(p.amount)",
        "sum(p.amount::DECIMAL(9, 2))",
        "count(p.u)",
        "max(p.seen)",
        "max(p.seen::TIMESTAMPTZ)",
        "max(p.seen::DATE)",
        "max(p.amount > 40)",
        "max(p.amount::VARCHAR)",
        "list(p.amount ORDER BY p.seen)",
        "{'total': sum(p.amount), 'n': count(*)}",
        # 1 nanosecond and 1 month against 30 days would both be lost in Python or DuckDB equality.
        "epoch_ns(TIMESTAMP '2024-01-01')::HUGEINT + count(p.u)",
        "make_timestamp_ns(1700000000000000000 + count(p.u))",
        "CASE WHEN count(p.u) = 1 THEN INTERVAL 1 MONTH WHEN count(p.u) = 0 THEN INTERVAL 0 DAY "
        "ELSE INTERVAL 30 DAY END",
    ],
)
def test_every_type_shows_a_leak(run: Check, value: str) -> None:
    result = run(f"SELECT e.id, {value} AS v FROM ex e LEFT JOIN p ON p.u = e.u GROUP BY 1")
    assert result.verdict is VerifyVerdict.LEAK_EXPOSED
    assert ("1", "v") in seen(result)


def test_unsupported_mixed_type_is_refused(run: Check) -> None:
    with pytest.raises(LeakcheckError, match="cannot compare column 'v'"):
        run("SELECT id, {'a': 1.0::DOUBLE, 'b': INTERVAL 1 DAY} AS v FROM ex")


def test_tolerance_is_configurable(run: Check) -> None:
    query = (
        "SELECT e.id, 1 + count(p.u) * 1e-4::DOUBLE AS v FROM ex e LEFT JOIN p USING (u) GROUP BY 1"
    )
    assert run(query).exit_code == 1
    assert run(query, P % "", "tolerance: {absolute: 0.01}").exit_code == 0


def test_composite_ids(database, tmp_path) -> None:  # type: ignore[no-untyped-def]
    from sql_leakcheck.config import parse_config
    from sql_leakcheck.verify import verify

    config = parse_config(
        "version: 1\nexamples: {table: ex, id: [u, cut_day], cutoff: cut}\n"
        "sources: {p: {available_time: seen, known_by: available_time}}"
    )
    path = database(TABLES.replace("v(id, u, cut);", "v(id, u, cut);\nALTER TABLE ex ADD COLUMN "
                                   "cut_day DATE; UPDATE ex SET cut_day = cut::DATE;"))  # fmt: skip
    query = "SELECT e.u, e.cut_day, count(p.u) AS n FROM ex e LEFT JOIN p USING (u) GROUP BY ALL"
    first = verify(query, path, config).witnesses[0].difference
    assert (first.example, first.baseline, first.changed) == (("1", "2024-01-02"), "3", "1")


@pytest.mark.parametrize("value", ["{}", "[{}]", "{{'k': {}}}"])
def test_a_change_of_case_counts_despite_a_collation(run: Check, value: str) -> None:
    tables = """
    CREATE TABLE ex AS SELECT 1 AS id, 1 AS u, TIMESTAMP '2024-01-02' AS cut;
    CREATE TABLE p AS SELECT * FROM (VALUES (1, 'A', TIMESTAMP '2024-01-01'), (1, 'a', TIMESTAMP '2024-01-09')) v(u, k, seen);
    """
    shown = value.format("max(p.k) COLLATE NOCASE")
    query = f"SELECT e.id, {shown} AS v FROM ex e JOIN p ON p.u = e.u GROUP BY e.id"
    assert (
        run(query, "  p: {available_time: seen, known_by: available_time}", sql=tables).exit_code
        == 1
    )


def test_every_feature_of_a_wide_table_is_compared(run: Check) -> None:
    values = ", ".join(f"coalesce(sum(p.amount), 0) + {i} AS v{i}" for i in range(250))
    result = run(f"SELECT e.id, {values} FROM ex e LEFT JOIN p ON p.u = e.u GROUP BY e.id", P % "")
    assert {w.difference.feature for w in result.witnesses} == {f"v{i}" for i in range(250)}
    places = [w.place for w in result.witnesses]
    assert places == sorted(places)
