import math
from pathlib import Path

import duckdb
import pytest
from conftest import CONFIG as CONFIG_TEXT
from conftest import P, R, S, make_config
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from sql_leakcheck.config import parse_config
from sql_leakcheck.models import CheckResult, CheckVerdict, JoinResult, LeakcheckError
from sql_leakcheck.static_rule import check
from sql_leakcheck.verify import verify

LEAK, OK, SKIP = CheckVerdict.LEAK001, CheckVerdict.NO_FINDING, CheckVerdict.NOT_ANALYZED
CONFIG = make_config(P % "", R, S)
Q = "SELECT e.id, sum(p.amount) AS v FROM ex e LEFT JOIN p ON p.u = e.u{on}{rest} GROUP BY e.id"


def run(query: str) -> CheckResult:
    return check(query, CONFIG)


def only(query: str) -> JoinResult:
    [join] = run(query).joins
    return join


def verdicts(query: str) -> list[tuple[str, CheckVerdict]]:
    return [(join.alias, join.verdict) for join in run(query).joins]


@pytest.mark.parametrize(
    ("on", "verdict"),
    [
        ("", LEAK),
        (" AND p.seen <= e.cut", OK),
        (" AND p.seen < e.cut", OK),
        (" AND e.cut >= p.seen", OK),
        (" AND e.cut > p.seen", OK),
        (" AND P.SEEN <= E.Cut", OK),
        (' AND "p"."seen" <= "e"."cut"', OK),
        (" AND (p.amount > 1 AND (p.seen <= e.cut))", OK),
        (" AND ((p.seen) <= (e.cut))", OK),
        (" AND p.seen <= e.cut AND p.seen >= e.cut - INTERVAL 30 DAY", OK),
        (" AND p.made <= e.cut", LEAK),  # wrong clock
        (" AND p.amount > 100", LEAK),
        (" AND p.amount IS NOT NULL", LEAK),
        (" AND lower(p.kind) = 'web'", LEAK),
        (" AND NOT (p.amount > 100)", SKIP),
        (" AND false", SKIP),
        # Points the wrong way, or not a bound at all
        (" AND p.seen >= e.cut", SKIP),
        (" AND e.cut <= p.seen", SKIP),
        (" AND p.seen = e.cut", SKIP),
        (" AND p.seen <> e.cut", SKIP),
        # Not a positive, top-level condition
        (" AND NOT (p.seen <= e.cut)", SKIP),
        (" AND NOT p.seen <= e.cut", SKIP),
        (" AND NOT NOT (p.seen <= e.cut)", SKIP),
        (" AND (p.seen <= e.cut) IS FALSE", SKIP),
        (" AND (p.seen <= e.cut) = false", SKIP),
        (" AND (p.seen <= e.cut OR p.amount > 5)", SKIP),
        (" OR p.seen <= e.cut", SKIP),
        (" AND p.seen BETWEEN e.cut - INTERVAL 30 DAY AND e.cut", OK),
        (" AND p.seen BETWEEN e.cut AND e.cut + INTERVAL 1 DAY", LEAK),
        (" AND p.seen::DATE <= e.cut::DATE", LEAK),
        (" AND p.seen::DATE < e.cut::DATE", OK),
        (" AND CAST(e.cut AS DATE) > CAST(p.seen AS DATE)", OK),
        (" AND p.seen <= date_trunc('month', e.cut)", OK),
        (" AND p.seen <= e.cut - INTERVAL 1 DAY", OK),
        (" AND e.cut - INTERVAL '2 days' >= p.seen", OK),
        (" AND p.seen <= e.cut + INTERVAL 1 DAY", LEAK),
        (" AND p.seen - INTERVAL 1 DAY <= e.cut", LEAK),
        (" AND p.seen <= e.cut - INTERVAL '-1 day'", LEAK),
        (" AND p.seen::DATE <= e.cut::DATE AND p.seen <= e.cut", OK),
        # Bounds whose behavior depends on an expression or an unsupported interval
        (" AND p.seen <= e.cut - e.offset_interval", SKIP),
        (" AND p.seen <= e.cut - INTERVAL '-1 day 2 hours'", SKIP),
        (" AND p.seen <= e.cut - INTERVAL (0.5) DAY", SKIP),
        (" AND p.seen BETWEEN e.cut + INTERVAL 2 DAY AND e.cut + INTERVAL 1 DAY", SKIP),
        (" AND p.seen::DATE <= e.cut::DATE AND p.seen <= e.cut - e.offset_interval", SKIP),
        # Deferred or not understood
        (" AND p.seen <= now()", SKIP),
        (" AND p.seen <= TIMESTAMP '2024-01-01'", SKIP),
        (" AND p.seen <= (SELECT max(x.cut) FROM ex x)", SKIP),
        (" AND p.made <= e.cut - INTERVAL 2 DAY", SKIP),  # may stand in for arrival time
        (" AND p.other_day <= e.day", SKIP),
        (" AND p.other_day < '2024-01-01'", SKIP),
        (" AND seen <= cut", SKIP),
        (" AND p.seen <= cut", SKIP),
        (" AND p.seen <= p.cut", SKIP),
        (" AND e.seen <= e.cut", SKIP),
        (" AND p.u IN (SELECT u FROM s)", SKIP),
    ],
)
def test_on_conditions(on: str, verdict: CheckVerdict) -> None:
    result = run(Q.format(on=on, rest=""))
    assert result.joins[0].verdict is verdict
    assert result.exit_code == {LEAK: 1, OK: 0, SKIP: 2}[verdict]


@pytest.mark.parametrize(
    ("rest", "verdict"),
    [
        (" WHERE p.seen <= e.cut", OK),
        (" WHERE p.seen <= e.cut AND e.u > 0", OK),
        (" WHERE e.u > 0", LEAK),
        (" WHERE month(e.cut) = 1", LEAK),
        (" WHERE p.made <= e.cut", LEAK),
        (" WHERE p.seen::DATE <= e.cut::DATE", LEAK),
        (" WHERE p.seen BETWEEN e.cut - INTERVAL 30 DAY AND e.cut", OK),
        (" WHERE p.seen <= e.cut OR p.seen IS NULL", SKIP),
        (" WHERE e.u = 1 OR e.u = 2", SKIP),
        (" WHERE (e.u = 1 OR e.u = 2) AND p.seen <= e.cut", SKIP),
        (" WHERE NOT (p.seen > e.cut)", SKIP),
        (" WHERE p.other <= e.cut", SKIP),
    ],
)
def test_where_conditions(rest: str, verdict: CheckVerdict) -> None:
    assert only(Q.format(on="", rest=rest)).verdict is verdict


def test_where_containing_or_wins_over_a_good_on() -> None:
    query = Q.format(on=" AND p.seen <= e.cut", rest=" WHERE e.u = 1 OR e.u = 2")
    assert "WHERE clause contains OR" in only(query).message


def test_left_join_bound_in_where_gets_a_note() -> None:
    query = Q.format(on="", rest=" WHERE p.seen <= e.cut")
    assert "no matching history are dropped" in str(only(query).note)
    assert only(query.replace("LEFT JOIN", "JOIN")).note is None
    assert only(Q.format(on=" AND p.seen <= e.cut", rest=" WHERE p.seen <= e.cut")).note is None


@pytest.mark.parametrize(
    "join",
    [
        "RIGHT JOIN p ON p.u = e.u AND p.seen <= e.cut",
        "FULL JOIN p ON p.u = e.u AND p.seen <= e.cut",
        "FULL OUTER JOIN p ON p.u = e.u AND p.seen <= e.cut",
        "CROSS JOIN p",
        ", p",
        ", p WHERE p.seen <= e.cut",
        "NATURAL JOIN p",
        "SEMI JOIN p ON p.u = e.u AND p.seen <= e.cut",
        "ANTI JOIN p ON p.u = e.u AND p.seen <= e.cut",
        "POSITIONAL JOIN p",
        "JOIN LATERAL (SELECT * FROM p WHERE p.seen <= e.cut) p ON true",
        "LEFT JOIN p ON p.u = e.u AND p.seen <= e.cut RIGHT JOIN s ON s.u = e.u",
        "LEFT JOIN p ON p.u = e.u AND p.seen <= e.cut CROSS JOIN s",
        "LEFT JOIN p AS p(u, amount, seen, made) ON p.u = e.u AND p.seen <= e.cut",
        "LEFT JOIN (p JOIN s USING (u)) ON p.u = e.u AND p.seen <= e.cut",
        "JOIN p USING (u, seen)",
    ],
)
def test_unsupported_joins(join: str) -> None:
    assert only(f"SELECT e.id, 1 AS v FROM ex e {join}").verdict is SKIP


def test_using_without_a_time_is_a_leak() -> None:
    assert (
        only("SELECT e.id, sum(p.amount) AS v FROM ex e JOIN p USING (u) GROUP BY 1").verdict
        is LEAK
    )


# Aliases


def test_each_alias_needs_its_own_bound() -> None:
    two = "SELECT e.id FROM ex e LEFT JOIN p p1 ON p1.u = e.u{a} LEFT JOIN p p2 ON p2.u = e.u{b}"
    p1, p2 = " AND p1.seen <= e.cut", " AND p2.seen <= e.cut"
    assert verdicts(two.format(a=p1, b=p2)) == [("p1", OK), ("p2", OK)]
    assert verdicts(two.format(a=p1, b="")) == [("p1", OK), ("p2", LEAK)]
    assert verdicts(two.format(a="", b=p2)) == [("p1", LEAK), ("p2", OK)]
    # A condition on p1 written in p2's ON bounds neither of them.
    assert verdicts(two.format(a="", b=p1)) == [("p1", SKIP), ("p2", SKIP)]


def test_cutoff_must_come_from_the_examples_alias() -> None:
    query = "SELECT e.id FROM ex e LEFT JOIN s ON s.u = e.u LEFT JOIN p ON p.u = e.u AND p.seen <= s.cut"
    assert only(query).verdict is SKIP
    query = (
        "SELECT e.id FROM ex e JOIN ex e2 ON true LEFT JOIN p ON p.u = e.u AND p.seen <= e{}.cut"
    )
    for number in ("", "2"):
        assert "more than once" in only(query.format(number)).message


# CTEs

CTE = (
    "WITH q AS ({cte})\nSELECT e.id, sum(q.amount) AS v\nFROM ex e\n"
    "LEFT JOIN q\n  ON q.u = e.u{on}\nGROUP BY 1"
)


@pytest.mark.parametrize(
    ("cte", "on", "verdict"),
    [
        ("SELECT u, amount, seen AS t FROM p", " AND q.t <= e.cut", OK),
        ("SELECT p.u, p.amount, p.seen t FROM p", " AND q.t <= e.cut", OK),
        ("SELECT x.u, x.seen t FROM p x", " AND q.t <= e.cut", OK),
        ("SELECT * FROM p", " AND q.seen <= e.cut", OK),
        ("SELECT p.* FROM p", " AND q.seen <= e.cut", OK),
        ("SELECT u, amount, seen AS t FROM p", "", LEAK),
        ("SELECT u, amount FROM p", "", LEAK),
        ("SELECT * FROM p", "", LEAK),
        ("SELECT u, made AS seen, seen AS made FROM p", " AND q.seen <= e.cut", LEAK),  # swapped
        ("SELECT u, made AS seen, seen AS made FROM p", " AND q.made <= e.cut", OK),
        ("SELECT u, made AS t FROM p", " AND q.t <= e.cut", LEAK),
        ("SELECT u, seen AS t FROM p", " AND q.seen <= e.cut", SKIP),
        ("SELECT u, amount, seen FROM p WHERE amount > 0", " AND q.seen <= e.cut", SKIP),
        ("SELECT u, max(seen) AS seen FROM p GROUP BY u", " AND q.seen <= e.cut", SKIP),
        ("SELECT DISTINCT u, seen FROM p", " AND q.seen <= e.cut", SKIP),
        ("SELECT u, seen FROM p LIMIT 5", " AND q.seen <= e.cut", SKIP),
        ("SELECT u, seen + INTERVAL 1 DAY AS seen FROM p", " AND q.seen <= e.cut", SKIP),
        ("SELECT p.u, p.seen FROM p JOIN s USING (u)", " AND q.seen <= e.cut", SKIP),
        ("SELECT *, made AS seen FROM p", " AND q.seen <= e.cut", SKIP),
        ("SELECT * EXCLUDE (amount) FROM p", " AND q.seen <= e.cut", SKIP),
        ("SELECT u, seen, made AS seen FROM p", " AND q.seen <= e.cut", SKIP),
        ("SELECT u, seen FROM p UNION ALL SELECT u, seen FROM p", " AND q.seen <= e.cut", SKIP),
    ],
)
def test_one_cte(cte: str, on: str, verdict: CheckVerdict) -> None:
    assert run(CTE.format(cte=cte, on=on)).joins[0].verdict is verdict


def test_bound_is_traced_through_two_ctes() -> None:
    query = (
        "WITH a AS (SELECT * FROM p), b AS (SELECT * FROM a) "
        "SELECT e.id FROM ex e LEFT JOIN b ON b.u = e.u AND b.seen <= e.cut"
    )
    assert only(query).verdict is OK


def test_cte_column_list_and_unused_cte() -> None:
    query = (
        "WITH q(u, seen) AS (SELECT u, made FROM p) SELECT e.id FROM ex e JOIN q ON q.seen <= e.cut"
    )
    assert only(query).verdict is SKIP
    assert "never used" in only("WITH q AS (SELECT u FROM p) SELECT e.id FROM ex e").message


def test_cte_that_shadows_the_table_name() -> None:
    query = (
        "WITH p AS (SELECT u, seen AS t FROM p) SELECT e.id FROM ex e LEFT JOIN p ON p.u = e.u{}"
    )
    assert only(query.format(" AND p.t <= e.cut")).verdict is OK
    assert only(query.format("")).verdict is LEAK


def test_each_use_of_a_cte_gets_a_verdict() -> None:
    query = (
        "WITH q AS (SELECT u, seen FROM p) SELECT e.id, (SELECT count(*) FROM q) AS n FROM ex e "
        "LEFT JOIN q a ON a.u = e.u LEFT JOIN q b ON b.u = e.u AND b.seen <= e.cut"
    )
    assert sorted(verdicts(query)) == [("a", LEAK), ("b", OK), ("q", SKIP)]


# The bound may be somewhere else: these are correct queries and must never be LEAK001.


@pytest.mark.parametrize(
    "query",
    [
        "SELECT e.id, sum(p.amount) FILTER (WHERE p.seen <= e.cut) v FROM ex e JOIN p ON p.u = e.u GROUP BY 1",
        "SELECT e.id, sum(CASE WHEN p.seen <= e.cut THEN p.amount END) v FROM ex e JOIN p ON p.u = e.u GROUP BY 1",
        "SELECT e.id, sum(if(e.cut >= p.seen, p.amount, 0)) v FROM ex e JOIN p USING (u) GROUP BY 1",
        "WITH j AS (SELECT e.id, e.cut, p.amount, p.seen AS t FROM ex e LEFT JOIN p ON p.u = e.u) "
        "SELECT id, sum(amount) FILTER (WHERE t <= cut) v FROM j GROUP BY 1",
        "WITH j AS (SELECT * FROM ex e LEFT JOIN p ON p.u = e.u) "
        "SELECT id, sum(amount) FILTER (WHERE seen <= cut) v FROM j GROUP BY 1",
        "SELECT id, sum(amount) v FROM (SELECT * FROM ex e LEFT JOIN p ON p.u = e.u) WHERE seen <= cut GROUP BY 1",
        "WITH q AS (SELECT u, amount, seen AS t FROM p) SELECT e.id, sum(q.amount) FILTER "
        "(WHERE q.t <= e.cut) v FROM ex e JOIN q ON q.u = e.u GROUP BY 1",
        "WITH q AS (SELECT u, seen AS t FROM p), j AS (SELECT * FROM ex e LEFT JOIN q ON q.u = e.u) "
        "SELECT id, count(*) FILTER (WHERE t <= cut) v FROM j GROUP BY 1",
        "WITH j(a, b, c, d, f, g, h) AS (SELECT * FROM ex e LEFT JOIN p ON p.u = e.u) "
        "SELECT a AS id, sum(f) FILTER (WHERE h <= c) v FROM j GROUP BY 1",
        "WITH j AS (SELECT * RENAME (seen AS z) FROM ex e LEFT JOIN p ON p.u = e.u) "
        "SELECT id, sum(amount) FILTER (WHERE z <= cut) v FROM j GROUP BY 1",
        "SELECT e.id, count(p) FILTER (WHERE (p).seen <= e.cut) v FROM ex e JOIN p ON p.u = e.u GROUP BY 1",
        "SELECT e.id, count(*) v FROM ex e JOIN p ON p.u = e.u JOIN s ON s.u = e.u AND p.seen <= e.cut GROUP BY 1",
        "SELECT e.id, count(*) v FROM ex e JOIN p ON p.u = e.u JOIN s ON p.x <= e.cut GROUP BY 1",
        "SELECT e.id, sum(p.amount) v FROM ex e JOIN p ON p.u = e.u GROUP BY 1 HAVING max(p.x) <= max(e.cut)",
        "SELECT e.id, count(*) FILTER (WHERE seen <= cut) v FROM ex e JOIN p ON p.u = e.u GROUP BY 1",
        "SELECT e.id, count(*) FILTER (WHERE x <= cut) v FROM ex e JOIN p ON p.u = e.u GROUP BY 1",
        "SELECT e.id, p.amount v FROM ex e JOIN p ON p.u = e.u QUALIFY row_number() OVER (ORDER BY p.seen) = 1",
        "SELECT DISTINCT ON (e.id) e.id, p.amount v FROM ex e JOIN p ON p.u = e.u ORDER BY e.id, p.seen",
    ],
)
def test_no_false_alarm_when_the_bound_may_be_elsewhere(query: str) -> None:
    assert all(join.verdict is SKIP for join in run(query).joins)


@pytest.mark.parametrize(
    "query",
    [
        # Unrelated uses of the same column names must not hide a real leak.
        "SELECT e.id, e.cut, month(e.cut) m, sum(p.amount) v FROM ex e JOIN p ON p.u = e.u GROUP BY ALL",
        "SELECT e.id, e.cut, sum(p.amount) v FROM ex e JOIN p ON p.u = e.u GROUP BY e.id, e.cut ORDER BY e.cut",
        "WITH q AS (SELECT u, seen FROM r) SELECT e.id, count(p.u) v, count(q.u) w FROM ex e "
        "LEFT JOIN p ON p.u = e.u LEFT JOIN q ON q.u = e.u AND q.seen <= e.cut GROUP BY 1",
        "SELECT e.id, count(p.u) v FROM ex e LEFT JOIN p ON p.u = e.u LEFT JOIN r ON r.u = e.u "
        "AND r.seen <= e.cut GROUP BY 1",
        "WITH j AS (SELECT e.id, p.amount FROM ex e LEFT JOIN p ON p.u = e.u) SELECT id, sum(amount) v FROM j GROUP BY 1",
        "SELECT main.ex.id, sum(amount) v FROM main.ex JOIN main.p ON p.u = ex.u GROUP BY 1",
    ],
)
def test_real_leaks_are_still_reported(query: str) -> None:
    found = {join.source: join.verdict for join in run(query).joins}
    assert found.pop("p") is LEAK
    assert set(found.values()) <= {OK}


# A bounded row must also stay with its own example.

JOINED = (
    "WITH j AS (SELECT e.id, e.u, p.amount FROM ex e LEFT JOIN p ON p.u = e.u AND p.seen <= e.cut)"
)


@pytest.mark.parametrize(
    "query",
    [
        JOINED
        + ", a AS (SELECT u, sum(amount) s FROM j GROUP BY u) SELECT DISTINCT j.id, a.s FROM j JOIN a USING (u)",
        JOINED + " SELECT DISTINCT id, (SELECT sum(amount) FROM j x WHERE x.u = j.u) v FROM j",
        JOINED + " SELECT unnest(list(id)) AS id, sum(amount) v FROM j GROUP BY u",
        JOINED + " SELECT max(id) AS id, sum(amount) v FROM j GROUP BY u",
        JOINED + " SELECT s.u AS id, (SELECT sum(amount) FROM j) v FROM s",
        "SELECT unnest(list(DISTINCT e.id)) id, sum(p.amount) v FROM ex e JOIN p ON p.u = e.u AND p.seen <= e.cut GROUP BY e.u",
        "SELECT e.id, sum(p.amount) v FROM ex e JOIN p ON p.u = e.u AND p.seen <= e.cut GROUP BY ROLLUP (e.id)",
        "SELECT e.id, sum(p.amount) v FROM ex e JOIN p ON p.u = e.u AND p.seen <= e.cut GROUP BY CUBE (e.id)",
        "SELECT e.id, sum(p.amount) v FROM ex e JOIN p ON p.u = e.u AND p.seen <= e.cut GROUP BY GROUPING SETS ((e.id), ())",
        "SELECT p.u AS id, sum(p.amount) v FROM ex e JOIN p ON p.u = e.u AND p.seen <= e.cut GROUP BY 1",
        "WITH j(a, b) AS (SELECT e.id, p.amount FROM ex e JOIN p ON p.u = e.u AND p.seen <= e.cut) SELECT a AS id, b FROM j",
    ],
)
def test_rows_that_may_reach_other_examples_are_not_a_pass(query: str) -> None:
    assert only(query).verdict is SKIP


@pytest.mark.parametrize(
    "query",
    [
        JOINED + " SELECT id, sum(amount) v FROM j GROUP BY id",
        JOINED + " SELECT j.id, s.grp, sum(j.amount) v FROM j LEFT JOIN s USING (u) GROUP BY ALL",
        JOINED
        + ", k AS (SELECT id AS x, amount FROM j) SELECT x AS id, max(amount) v FROM k GROUP BY 1",
        "SELECT * FROM (SELECT e.id, sum(p.amount) v FROM ex e JOIN p ON p.u = e.u AND p.seen <= e.cut GROUP BY e.id) t",
        "SELECT e.*, p.amount FROM ex e LEFT JOIN p ON p.u = e.u AND p.seen <= e.cut",
        "SELECT id, sum(p.amount) v FROM ex e LEFT JOIN p ON p.u = e.u AND p.seen <= e.cut GROUP BY id",
    ],
)
def test_steps_that_keep_the_example_id_still_pass(query: str) -> None:
    assert only(query).verdict is OK


def test_every_part_of_a_composite_id_is_needed() -> None:
    config = parse_config(CONFIG_TEXT.format(sources=P % "").replace("id: id", "id: [id, u]"))
    query = "SELECT e.id{} , sum(p.amount) v FROM ex e JOIN p ON p.u = e.u AND p.seen <= e.cut GROUP BY ALL"
    assert check(query.format(", e.u"), config).joins[0].verdict is OK
    assert "example ID 'u'" in check(query.format(""), config).joins[0].message


@pytest.mark.parametrize(
    "condition",
    ["p.arrived <= e.day", "e.day >= p.arrived", "date_diff('day', p.arrived, e.day) >= 0", "p.arrived < '2024-01-01'",
     "(p.arrived <= e.day) = true", "p.arrived BETWEEN e.day - 9 AND e.day", "p.pid IN (SELECT u FROM s)",
     "EXISTS (SELECT 1 FROM s WHERE s.u = p.pid)", "greatest(p.arrived, e.day) = e.day"],
)  # fmt: skip
@pytest.mark.parametrize(
    "query",
    [
        "SELECT e.id, sum(p.amount) v FROM ex e JOIN p ON p.u = e.u WHERE {} GROUP BY 1",
        "SELECT e.id, sum(p.amount) v FROM ex e JOIN p ON p.u = e.u AND {} GROUP BY 1",
        "SELECT e.id, sum(CASE WHEN {} THEN p.amount END) v FROM ex e JOIN p ON p.u = e.u GROUP BY 1",
    ],
)
def test_a_bound_on_another_time_column_is_not_a_leak(query: str, condition: str) -> None:
    assert only(query.format(condition)).verdict is SKIP


@pytest.mark.parametrize(
    "where", ["p.amount > 5", "p.kind = 'web'", "e.day > '2024-01-01'", "p.amount IS NOT NULL"]
)
def test_plain_filters_do_not_hide_a_leak(where: str) -> None:
    assert only(Q.format(on="", rest=f" WHERE {where}")).verdict is LEAK


def test_suggested_fixes_are_valid_sql() -> None:
    names = "version: 1\nexamples: {table: ex, id: id, cutoff: cut off}\nsources:\n  order: {available_time: seen at, known_by: available_time}\n"
    query = (
        'SELECT E.id, count(*) v FROM ex E JOIN "order" "My P" ON "My P".u = E.u{} GROUP BY E.id'
    )
    message = check(query.format(""), parse_config(names)).joins[0].message
    assert message.endswith('Add to ON: AND "My P"."seen at" <= E."cut off"')
    fixed = query.format(" " + message.split("Add to ON: ")[1])
    assert check(fixed, parse_config(names)).joins[0].verdict is OK
    using = only("SELECT e.id, sum(p.amount) AS v FROM ex e JOIN p USING (u) GROUP BY 1").message
    assert "rewrite it as ON and add: AND p.seen <= e.cut" in using


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("SELECT e.id, (SELECT sum(amount) FROM p WHERE p.u = e.u) v FROM ex e", "in a subquery"),
        ("SELECT e.id FROM ex e JOIN (SELECT * FROM p) q ON q.u = e.u", "subquery in FROM"),
        ("SELECT e.id FROM p JOIN ex e ON p.u = e.u AND p.seen <= e.cut", "does not start FROM"),
        ("SELECT p.u FROM p", "does not read the examples table"),
        ("SELECT e.id FROM ex e UNION SELECT u FROM p", "set operations"),
        (
            "SELECT e.id, sum(p.u) OVER () v FROM ex e JOIN p ON p.u = e.u AND p.seen <= e.cut",
            "window",
        ),
        ("SELECT e.id FROM (SELECT * FROM ex) e JOIN p ON p.u = e.u", "does not start FROM"),
        (
            "WITH q AS (SELECT * FROM p) SELECT e.id FROM ex e WHERE e.u IN (SELECT u FROM q)",
            "its CTE is used",
        ),
    ],
)
def test_other_uses_are_not_analyzed(query: str, message: str) -> None:
    join = only(query)
    assert join.verdict is SKIP
    assert message in join.message


def test_no_timed_source_means_nothing_to_report() -> None:
    result = run("SELECT e.id, s.grp FROM ex e LEFT JOIN s ON s.u = e.u")
    assert (result.joins, result.exit_code) == ([], 0)


def test_leak_wins_over_not_analyzed() -> None:
    query = "SELECT e.id, (SELECT count(*) FROM r) AS n FROM ex e LEFT JOIN p ON p.u = e.u"
    assert run(query).exit_code == 1


def test_messages_and_trace() -> None:
    join = only(
        CTE.format(cte="SELECT u, amount, made AS b, seen AS t FROM p", on=" AND q.b <= e.cut")
    )
    assert "bounded on event time, but this source is known by seen" in join.message
    assert join.message.endswith("Add to ON: AND q.t <= e.cut")
    assert join.trace == ("q.t", "p.seen")
    assert (join.line, join.column) == (4, 1)
    hidden = only(CTE.format(cte="SELECT u, amount FROM p", on=""))
    assert hidden.message.endswith("Select seen in the CTE, then bound it in ON with <= e.cut")
    assert hidden.trace == ("q", "p (seen is not selected by the CTE)")


@pytest.mark.parametrize(
    ("query", "place"),
    [
        ("SELECT e.id\nFROM ex e\n  LEFT OUTER JOIN p ON p.u = e.u", (3, 3)),
        ("SELECT e.id\r\nFROM ex e\r\n\tinner join\r\n p ON p.u = e.u", (3, 2)),
        ("-- 😀 é\nSELECT '😀', e.id FROM ex e JOIN p ON p.u = e.u", (2, 28)),
        ("/* a\n b */ SELECT e.id FROM ex e JOIN s ON s.u = e.u\nJOIN p ON p.u = e.u", (3, 1)),
        ("SELECT e.id, (\n  SELECT 1 FROM p) FROM ex e", (2, 17)),
        ('SELECT e.id FROM ex e\nJOIN main."p" AS "p x" ON "p x".u = e.u', (2, 1)),
    ],
)
def test_positions(query: str, place: tuple[int, int]) -> None:
    join = only(query)
    assert (join.line, join.column) == place


@pytest.mark.parametrize(
    "query",
    [
        "",
        "SELECT",
        "SELECT * FROM nope",
        "DROP TABLE p",
        "SELECT {{ x }} FROM ex",
        "SELECT 1; SELECT 2",
    ],
)
def test_bad_queries(query: str) -> None:
    with pytest.raises(LeakcheckError):
        run(query)


def test_parsers_that_disagree_are_not_a_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sql_leakcheck.static_rule._Checker.run", lambda _: CheckResult([]))
    with pytest.raises(LeakcheckError, match="parsers disagree about p"):
        run(Q.format(on="", rest=""))


# Generated queries, judged by the static rule and then actually run by the verifier.


@pytest.fixture(scope="module")
def database(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("generated") / "g.duckdb"
    with duckdb.connect(str(path)) as connection:
        connection.execute("""
        CREATE TABLE ex AS SELECT i AS id, i % 4 AS u, TIMESTAMP '2024-01-10' + to_hours(i * 7) AS cut
        FROM range(8) t(i);
        CREATE TABLE p AS SELECT i % 4 AS u, 100.0 + pow(1.7, i) AS amount, i % 3 AS k,
          TIMESTAMP '2024-01-08' + to_hours(i * 5) AS made,
          made + to_hours((i % 4) * 9) AS seen FROM range(36) t(i);
        CREATE TABLE r AS SELECT u, seen FROM p;
        CREATE TABLE s AS SELECT i AS u, i AS k FROM range(4) t(i);
        """)
    return path


ATOMS = st.sampled_from(
    ["{p}.{t} <= e.cut", "{p}.{t} < e.cut", "e.cut >= {p}.{t}", "{p}.{m} <= e.cut", "{p}.{t} >= e.cut",
     "{p}.{t} <= e.cut + INTERVAL 1 DAY", "{p}.{t} BETWEEN e.cut AND e.cut + INTERVAL 9 HOUR",
     "{p}.{t} BETWEEN e.cut - INTERVAL 9 DAY AND e.cut", "{p}.{t}::DATE <= e.cut::DATE",
     "{p}.amount > 0", "{p}.k < 3", "{p}.u = e.u", "true"]
)  # fmt: skip
CONDITIONS = st.recursive(
    ATOMS,
    lambda inner: st.one_of(
        st.tuples(inner, inner).map(lambda x: f"({x[0]} AND {x[1]})"),
        st.tuples(inner, inner).map(lambda x: f"({x[0]} OR {x[1]})"),
        inner.map(lambda x: f"NOT ({x})"),
        inner.map(lambda x: f"({x})"),
    ),
    max_leaves=4,
)


SIMPLE = st.sampled_from(
    [
        "{p}.{t} <= e.cut",
        "e.cut > {p}.{t}",
        "({p}.{t} <= e.cut)",
        "{p}.{m} <= e.cut",
        "{p}.amount > 0",
    ]
)
LATER = [
    "SELECT id, coalesce(sum(amount), 0) v FROM j GROUP BY id",
    "SELECT DISTINCT id, (SELECT coalesce(sum(amount), 0) FROM j x WHERE x.u = j.u) v FROM j",
    ", k AS (SELECT u, coalesce(sum(amount), 0) v FROM j GROUP BY u) SELECT DISTINCT j.id, k.v FROM j JOIN k USING (u)",
    "SELECT unnest(list(DISTINCT id)) AS id, coalesce(sum(amount), 0) v FROM j GROUP BY u",
    "SELECT j.id, s.k, coalesce(max(j.amount), 0) v FROM j LEFT JOIN s USING (u) GROUP BY ALL",
]
# Mostly shapes the rule understands, so that many queries reach a real verdict.
PARTS = st.one_of(SIMPLE, SIMPLE, SIMPLE, SIMPLE, CONDITIONS)


@st.composite
def queries(draw: st.DrawFn) -> str:
    through_cte = draw(st.booleans())
    names = {"t": "z", "m": "w"} if through_cte else {"t": "seen", "m": "made"}
    table = "q" if through_cte else "p"
    head = "WITH q AS (SELECT u, k, amount, made AS w, seen AS z FROM p) " if through_cte else ""
    joins, values = "", []
    for alias in ("a", "b")[: draw(st.integers(1, 2))]:
        kind = draw(st.sampled_from(["LEFT JOIN"] * 8 + ["JOIN"] * 3 + ["RIGHT JOIN", "FULL JOIN"]))
        extra = draw(st.lists(PARTS, max_size=2))
        other = draw(st.sampled_from([alias] * 8 + ["a"]))
        on = [f"{alias}.u = e.u", *(text.format(p=other, **names) for text in extra)]
        joins += f" {kind} {table} {alias} ON {' AND '.join(on)}"
        value = f"{alias}.amount"
        inside = draw(
            st.sampled_from([""] * 8 + [f" FILTER (WHERE {alias}.{names['t']} <= e.cut)"])
        )
        values.append(f"coalesce(sum({value}){inside}, 0) AS v_{alias}")
    where = draw(st.one_of(*[st.none()] * 5, PARTS))
    filters = f" WHERE {where.format(p='a', **names)}" if where else ""
    plain = f"{head}SELECT e.id, {', '.join(values)} FROM ex e{joins}{filters} GROUP BY e.id"
    if len(values) > 1 or draw(st.booleans()):
        return plain
    # Then a later step, which may or may not mix examples.
    start = f"{head}{',' if head else 'WITH'} j AS (SELECT e.id, e.u, a.amount FROM ex e{joins}{filters}) "
    return start + draw(st.sampled_from(LATER))


@settings(
    max_examples=150,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(query=queries())
def test_static_verdicts_agree_with_real_runs(database: Path, query: str) -> None:
    joins = run(query).joins
    assert joins
    found = {join.verdict for join in joins}
    if SKIP in found:
        return
    result = verify(query, database, make_config(P % "", S))
    if found == {OK}:
        assert not result.witnesses, "NO FINDING on every join, but the verifier exposed a leak"
    elif result.verdict != "ROW COVERAGE ERROR":  # a WHERE filter can drop whole examples
        assert result.witnesses, "LEAK001, but nothing changed"
    assert math.isfinite(result.exit_code)
