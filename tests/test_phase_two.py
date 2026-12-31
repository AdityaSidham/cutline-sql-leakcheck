"""Check the rule IDs and scope boundaries behind the Phase 2 score."""

import json

import pytest
from answer_key import (
    CONFIG,
    asof,
    bounded_window,
    chained,
    feature,
    preaggregate,
    scalar,
    separate_features,
    source_window,
    union,
    window,
)

from sql_leakcheck.config import parse_config
from sql_leakcheck.models import CheckVerdict
from sql_leakcheck.report import check_json, check_text
from sql_leakcheck.static_rule import check

SETTINGS = parse_config(CONFIG)
OK = CheckVerdict.NO_FINDING
UNKNOWN = CheckVerdict.NOT_ANALYZED


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (asof("p.seen <= e.cut"), [OK]),
        (asof("e.cut <= p.seen"), [CheckVerdict.LEAK001]),
        (asof("e.cut > p.made"), [CheckVerdict.LEAK001]),
        (asof("e.cut > p.other"), [UNKNOWN]),
        (chained("c.evt <= e.cut"), [CheckVerdict.LEAK001]),
        (chained("c.t <= e.cut"), [OK]),
        (separate_features("p.seen <= e.cut"), [OK, OK]),
        (separate_features(""), [OK, CheckVerdict.LEAK001]),
        (
            separate_features("p.seen <= e.cut").replace("b.id = a.id", "b.v = a.v"),
            [UNKNOWN, UNKNOWN],
        ),
        (union("p.seen <= e.cut", ""), [OK, CheckVerdict.LEAK001]),
        (union("p.seen <= e.cut", "p.seen < e.cut"), [OK, OK]),
        (union("p.seen <= e.cut", None).replace("id, NULL AS v", "NULL AS v, id"), [UNKNOWN]),
        (preaggregate("totals.last_seen <= e.cut"), [CheckVerdict.LEAK003]),
        (
            preaggregate().replace(
                "FROM p GROUP BY", "FROM p WHERE seen <= TIMESTAMP '2023-12-30' GROUP BY"
            ),
            [UNKNOWN],
        ),
        (preaggregate().replace("totals.v FROM", "NULL AS v FROM"), [UNKNOWN]),
        (source_window("lag", "ASC"), [OK]),
        (source_window("lag", "DESC"), [CheckVerdict.LEAK002]),
        (source_window("lead", "ASC"), [CheckVerdict.LEAK002]),
        (source_window("lead", "DESC"), [OK]),
        (source_window("lag", "ASC").replace("ORDER BY p.seen", "ORDER BY p.amount"), [UNKNOWN]),
        (window(True), [OK]),
        (window(False), [CheckVerdict.LEAK002]),
        (window(True, clock="made"), [CheckVerdict.LEAK002]),
        (window(True, "lead(amount IGNORE NULLS)"), [CheckVerdict.LEAK002]),
        (window(False, "lead(amount IGNORE NULLS)"), [OK]),
        (window(True, "lag(amount, customer)"), [UNKNOWN]),
        (
            window(True, "sum(amount)", frame=" ROWS BETWEEN CURRENT ROW AND 3 FOLLOWING"),
            [CheckVerdict.LEAK002],
        ),
        (window(True, "sum(amount)", frame=" ROWS BETWEEN 3 PRECEDING AND CURRENT ROW"), [OK]),
        (window(False, "sum(amount)", frame=" ROWS BETWEEN CURRENT ROW AND 3 FOLLOWING"), [OK]),
        (window(False, "rank()"), [CheckVerdict.LEAK002]),
        (bounded_window("lag(p.amount) OVER (PARTITION BY e.id ORDER BY p.seen DESC)"), [OK]),
        (
            bounded_window("lag(p.amount) OVER (PARTITION BY e.customer ORDER BY p.seen DESC)"),
            [UNKNOWN],
        ),
    ],
)
def test_phase_two_rules(query: str, expected: list[CheckVerdict]) -> None:
    assert [finding.verdict for finding in check(query, SETTINGS).joins] == expected


def test_waiver_only_covers_one_finding() -> None:
    query = """SELECT e.id, a.amount, b.amount FROM ex e
-- leakcheck: ignore LEAK001 reason="Snapshots are already frozen"
LEFT JOIN p a ON a.customer = e.customer LEFT JOIN p b ON b.customer = e.customer
"""
    result = check(query, SETTINGS)
    assert result.exit_code == 1
    assert [finding.waiver is not None for finding in result.joins] == [True, False]
    assert result.unused_waivers == []


@pytest.mark.parametrize(
    ("comment", "unused"),
    [
        ('-- leakcheck: ignore LEAK001 reason=""', True),
        ("-- leakcheck: ignore LEAK001", True),
        ('-- leakcheck: ignore LEAK002 reason="Different rule"', True),
        ('-- leakcheck: ignore LEAK001 reason="Too far away"\n', True),
        ('/* -- leakcheck: ignore LEAK001 reason="Block comment" */', False),
    ],
)
def test_waivers_need_matching_rule_reason_and_line(comment: str, unused: bool) -> None:
    query = f"""SELECT e.id, p.amount FROM ex e
{comment}
LEFT JOIN p ON p.customer = e.customer
"""
    result = check(query, SETTINGS)
    assert result.exit_code == 1
    assert bool(result.unused_waivers) is unused


def test_quoted_text_cannot_waive_a_finding() -> None:
    query = """SELECT e.id, p.amount, $$-- leakcheck: ignore LEAK001 reason="SQL string"$$
FROM ex e
LEFT JOIN p ON p.customer = e.customer
"""
    result = check(query, SETTINGS)
    assert result.exit_code == 1
    assert result.unused_waivers == []


BOUNDED = "FROM ex e LEFT JOIN p ON p.customer = e.customer AND p.seen <= e.cut"
LEAK2 = CheckVerdict.LEAK002


def history(use: str, value: str = "max(h.prev)") -> str:
    """A safe window next to one that looks ahead, joined with a correct bound."""
    return f"""
        WITH h AS (SELECT customer, seen, amount,
          lag(amount) OVER (PARTITION BY customer ORDER BY seen) AS prev,
          lead(amount) OVER (PARTITION BY customer ORDER BY seen) AS nxt FROM p)
        SELECT e.id, {value} AS v FROM ex e LEFT JOIN h
          ON h.customer = e.customer AND h.seen <= e.cut {use}"""


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (history("GROUP BY e.id"), OK),
        (history("AND h.nxt = 1 GROUP BY e.id"), LEAK2),
        (history("AND nxt = 1 GROUP BY e.id"), LEAK2),
        (history("WHERE h.nxt > 1 GROUP BY e.id"), LEAK2),
        (history("GROUP BY e.id HAVING max(h.nxt) > 1"), LEAK2),
        (history("GROUP BY e.id ORDER BY max(h.nxt)"), LEAK2),
        (
            history("WHERE h.seen <= e.cut", value="h.prev").replace(
                "h.customer = e.customer AND h.seen <= e.cut WHERE", "h.customer = e.customer WHERE"
            ),
            OK,
        ),
        (
            history("WHERE h.seen <= e.cut", value="h.prev").replace(
                "ON h.customer = e.customer AND h.seen <= e.cut", "USING (customer, nxt)"
            ),
            LEAK2,
        ),
        (
            f"WITH j AS ({history('WHERE h.nxt > 1', value='h.nxt, h.prev')}) "
            "SELECT id, sum(v) AS v FROM j GROUP BY id",
            LEAK2,
        ),
        (
            history(
                "QUALIFY row_number() OVER (PARTITION BY e.id ORDER BY h.nxt) = 1", value="h.prev"
            ),
            LEAK2,
        ),
        (history("", value="h.prev, h.*, 1"), LEAK2),
        (history("", value="h.prev, *, 1"), LEAK2),
        (f"WITH j AS ({history('', value='h.prev, h.*, 1')}) SELECT id, prev FROM j", UNKNOWN),
    ],
)
def test_every_use_of_a_source_window_counts(query: str, expected: CheckVerdict) -> None:
    [finding] = check(query, SETTINGS).joins
    assert finding.verdict is expected


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (f"SELECT e.id, sum(p.amount) AS v {BOUNDED} GROUP BY e.id ORDER BY 2 LIMIT 5", UNKNOWN),
        (f"SELECT e.id, p.amount AS v {BOUNDED} ORDER BY 2 OFFSET 3", UNKNOWN),
        (f"SELECT DISTINCT ON (e.customer) e.id, p.amount AS v {BOUNDED} ORDER BY 1, 2", UNKNOWN),
        (f"SELECT DISTINCT ON (e.id) e.id, p.amount AS v {BOUNDED} ORDER BY 1, 2", OK),
        (f"SELECT DISTINCT ON (p.k, e.id) e.id, p.amount AS v {BOUNDED}", OK),
        (f"SELECT DISTINCT ON (id) e.id, p.amount AS v {BOUNDED}", OK),
        (f"SELECT DISTINCT ON (id) e.id AS example, p.k AS id, p.amount AS v {BOUNDED}", UNKNOWN),
        (f"SELECT DISTINCT e.id, p.amount AS v {BOUNDED}", OK),
        (f"WITH j AS (SELECT e.id, p.amount {BOUNDED} LIMIT 9) SELECT * FROM j", UNKNOWN),
        (f"WITH j AS (SELECT e.id, p.amount {BOUNDED}) SELECT * FROM j LIMIT 9", UNKNOWN),
        (f"(SELECT e.id, p.amount {BOUNDED} LIMIT 9) UNION ALL SELECT id, 1 FROM ex", UNKNOWN),
        (f"{scalar('p.seen <= e.cut')} ORDER BY v LIMIT 5", UNKNOWN),
        (scalar("p.seen <= e.cut").replace("e.id,", "DISTINCT ON (e.customer) e.id,", 1), UNKNOWN),
        # A window in a later step, with and without the table name
        (
            f"WITH j AS (SELECT e.id, p.amount {BOUNDED}) "
            "SELECT id, max(amount) OVER (PARTITION BY id) AS v FROM j",
            OK,
        ),
        (
            f"WITH j AS (SELECT e.id, p.amount {BOUNDED}) "
            "SELECT id, max(amount) OVER (PARTITION BY amount) AS v FROM j",
            UNKNOWN,
        ),
    ],
)
def test_steps_that_choose_rows_across_examples(query: str, expected: CheckVerdict) -> None:
    [finding] = check(query, SETTINGS).joins
    assert finding.verdict is expected


@pytest.mark.parametrize("where", ["p.seen <= e.cut", "p.seen <= e.cut - INTERVAL 1 DAY"])
def test_a_where_bound_is_too_late_for_asof(where: str) -> None:
    [late] = check(f"{asof('e.cut >= p.made')} WHERE {where}", SETTINGS).joins
    assert late.verdict is CheckVerdict.LEAK001
    assert "WHERE runs after ASOF has picked a row" in late.message
    [safe] = check(f"{asof('e.cut >= p.seen')} WHERE {where}", SETTINGS).joins
    assert safe.verdict is OK


def test_asof_and_where_that_point_opposite_ways() -> None:
    [finding] = check(f"{asof('e.cut <= p.seen')} WHERE p.seen <= e.cut", SETTINGS).joins
    assert finding.verdict is UNKNOWN


def test_asof_fix_can_be_run() -> None:
    """DuckDB allows one inequality in an ASOF join, so a second bound cannot be added to it."""
    [finding] = check(asof("e.cut >= p.made"), SETTINGS).joins
    assert "Add to ON" not in finding.message
    assert finding.message.endswith("Compare p.seen with e.cut in the ASOF condition instead")


@pytest.mark.parametrize(
    "amount",
    [
        "lead(amount) OVER (PARTITION BY customer ORDER BY seen)",
        "CAST(sum(amount) OVER () AS INTEGER)",
        "(SELECT max(amount) FROM ex)",
    ],
)
def test_point_window_rows_must_be_plain(amount: str) -> None:
    query = window(True).replace("seen AS t, amount", f"seen AS t, {amount} AS amount")
    assert check(query, SETTINGS).joins[0].verdict is UNKNOWN


def subquery(value: str, bound: str = "", shown: str = "{}") -> str:
    where = f" AND {bound}" if bound else ""
    inner = f"(SELECT {value} FROM p WHERE p.customer = e.customer{where})"
    return f"SELECT e.id, {shown.format(inner)} AS v FROM ex e"


LEAK1 = CheckVerdict.LEAK001
LEAK3 = CheckVerdict.LEAK003


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (subquery("count(*)", "p.seen <= e.cut"), OK),
        (subquery("count(*)", "seen <= e.cut"), OK),
        (subquery("count(*)"), LEAK1),
        (subquery("sum(amount)", "p.made <= e.cut"), LEAK1),
        (subquery("coalesce(sum(p.amount), 0)", "p.seen < e.cut"), OK),
        (subquery("e.cut - max(p.seen)", "p.seen < e.cut"), OK),
        (subquery("sum(p.amount)", "p.seen <= e.cut", "coalesce({}, 0)"), OK),
        (subquery("sum(p.amount)", "", "coalesce({}, 0)"), LEAK1),
        (subquery("sum(p.amount)", "p.seen > e.cut - INTERVAL 9 DAY"), LEAK1),
        (subquery("sum(p.amount)", "p.seen > e.cut - INTERVAL 9 DAY AND p.seen <= e.cut"), OK),
        (subquery("sum(p.amount)", "p.amount < e.k AND p.seen <= e.cut"), OK),
        # The value may be limited somewhere the rule does not follow
        (subquery("sum(p.amount) FILTER (WHERE p.seen <= e.cut)"), UNKNOWN),
        (subquery("sum(CASE WHEN p.seen <= e.cut THEN p.amount END)"), UNKNOWN),
        (subquery("sum(CASE WHEN p.k = 1 THEN p.amount END)"), UNKNOWN),
        (subquery("sum(p.amount)", "", "CASE WHEN e.k = 1 THEN {} END"), UNKNOWN),
        (subquery("sum(p.amount)", "p.seen <= e.cut", "CASE WHEN e.k = 1 THEN {} END"), OK),
        (subquery("sum(p.amount)", "p.seen <= e.cut - e.delay"), UNKNOWN),
        (f"SELECT e.id, count(p.k) / (SELECT avg(amount) FROM p x) AS v {BOUNDED} GROUP BY e.id", LEAK1),
        ("SELECT e.id FROM ex e WHERE (SELECT count(*) FROM p WHERE p.seen <= e.cut) > 0", UNKNOWN),
    ],
)  # fmt: skip
def test_scalar_subqueries(query: str, expected: CheckVerdict) -> None:
    findings = {
        f.verdict for f in check(query, SETTINGS).joins if f.alias != "p" or "x)" not in query
    }
    assert findings == {expected}


@pytest.mark.parametrize(
    ("bound", "expected"),
    [
        ("p.made BETWEEN e.cut - INTERVAL 30 DAY AND e.cut", LEAK1),
        ("p.made > e.cut - INTERVAL 30 DAY AND p.made <= e.cut", LEAK1),
        ("p.made::DATE <= e.cut::DATE", LEAK1),
        ("p.seen > e.cut - INTERVAL 30 DAY", LEAK1),
        ("p.seen > e.cut - INTERVAL 30 DAY AND p.seen <= e.cut", OK),
        # Someone may be allowing for a known delay here, so this is not called a leak
        ("p.made <= e.cut - INTERVAL 2 DAY", UNKNOWN),
        ("p.made BETWEEN e.cut - INTERVAL 30 DAY AND e.cut - INTERVAL 2 DAY", UNKNOWN),
    ],
)
def test_ranges_on_either_clock(bound: str, expected: CheckVerdict) -> None:
    [finding] = check(feature(bound), SETTINGS).joins
    assert finding.verdict is expected


TOTAL = "WITH t AS (SELECT customer, avg(amount) AS m FROM p{where} GROUP BY {by}) SELECT {shown} FROM ex e {joins}"


@pytest.mark.parametrize(
    ("where", "by", "shown", "joins", "expected"),
    [
        ("", "customer", "e.id, t.m", "LEFT JOIN t USING (customer)", LEAK3),
        ("", "ALL", "e.id, m", "JOIN t ON t.customer = e.customer", LEAK3),
        (" WHERE k = 1", "customer", "e.id, coalesce(t.m, 0) AS v", "LEFT JOIN t USING (customer)", LEAK3),
        (" WHERE seen < TIMESTAMP '2020-01-01'", "customer", "e.id, t.m", "LEFT JOIN t USING (customer)", UNKNOWN),
        ("", "customer", "e.id, CASE WHEN e.k = 1 THEN t.m END AS v", "LEFT JOIN t USING (customer)", UNKNOWN),
        ("", "customer", "e.id, 1 AS v", "LEFT JOIN t USING (customer)", UNKNOWN),
        ("", "customer", "e.id, t.m", "LEFT JOIN t USING (m)", UNKNOWN),
    ],
)  # fmt: skip
def test_totals_joined_to_examples(
    where: str, by: str, shown: str, joins: str, expected: CheckVerdict
) -> None:
    query = TOTAL.format(where=where, by=by, shown=shown, joins=joins)
    [finding] = check(query, SETTINGS).joins
    assert finding.verdict is expected


def on_examples(
    second: str = "p.seen <= e.cut", tail: str = "LEFT JOIN b ON b.id = e.id", v: str = "b.v"
) -> str:
    one, two = feature("p.seen <= e.cut"), feature(second)
    return (
        f"WITH a AS ({one}), b AS ({two}) SELECT e.id, a.v, {v} AS w FROM ex e "
        f"LEFT JOIN a ON a.id = e.id {tail}"
    )


def test_feature_ctes_with_renamed_ids() -> None:
    query = (
        on_examples(tail="LEFT JOIN b ON b.id = a.example")
        .replace("a AS (SELECT e.id", "a AS (SELECT e.id AS example")
        .replace("a.id = e.id", "a.example = e.id")
    )
    assert [finding.verdict for finding in check(query, SETTINGS).joins] == [OK, OK]


def test_the_last_step_may_bound_a_feature() -> None:
    query = f"""
        WITH a AS ({feature("p.seen <= e.cut")}),
        b AS (SELECT e.id, p.* FROM ex e LEFT JOIN p ON p.customer = e.customer)
        SELECT e.id, a.v, CASE WHEN b.seen <= e.cut THEN b.amount END AS w
        FROM ex e LEFT JOIN a ON a.id = e.id LEFT JOIN b ON b.id = e.id"""
    assert [finding.verdict for finding in check(query, SETTINGS).joins] == [OK, UNKNOWN]


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (on_examples(), [OK, OK]),
        (on_examples(tail="LEFT JOIN b USING (id)"), [OK, OK]),
        (on_examples(tail="LEFT JOIN b ON b.id = a.id"), [OK, OK]),
        (on_examples(second=""), [OK, LEAK1]),
        (on_examples(second="p.made <= e.cut"), [OK, LEAK1]),
        (on_examples(tail="LEFT JOIN b ON b.id <= e.id"), [UNKNOWN, UNKNOWN]),
        (on_examples(tail="LEFT JOIN b ON b.id = e.customer"), [UNKNOWN, UNKNOWN]),
        (on_examples(tail="FULL JOIN b ON b.id = e.id"), [UNKNOWN, UNKNOWN]),
        (on_examples(tail="LEFT JOIN b ON b.id = e.id LEFT JOIN b c ON c.id < e.id"), [UNKNOWN, UNKNOWN]),
        (on_examples(tail="LEFT JOIN b ON b.id = e.id ORDER BY 2 LIMIT 3"), [UNKNOWN, UNKNOWN]),
        (on_examples(v="sum(b.v) OVER ()"), [UNKNOWN, UNKNOWN]),
        (
            on_examples(second="", v="CASE WHEN b.last <= e.cut THEN b.v END").replace(
                "SELECT e.id, sum(p.amount) AS v FROM ex e LEFT JOIN p ON p.customer = e.customer GROUP BY e.id",
                "SELECT e.id, p.amount AS v, p.seen AS last FROM ex e LEFT JOIN p ON p.customer = e.customer",
            ),
            [OK, UNKNOWN],
        ),
    ],
)  # fmt: skip
def test_feature_ctes_joined_back_to_the_examples(query: str, expected: list[CheckVerdict]) -> None:
    assert [finding.verdict for finding in check(query, SETTINGS).joins] == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("sum(amount) OVER (PARTITION BY customer)", LEAK2),
        ("amount / sum(amount) OVER (PARTITION BY customer)", LEAK2),
        ("seen - lag(seen) OVER (PARTITION BY customer ORDER BY seen)", OK),
        ("lead(seen) OVER (PARTITION BY customer ORDER BY seen) - seen", LEAK2),
        ("row_number() OVER (PARTITION BY customer)", UNKNOWN),
        ("lag(amount) OVER (ORDER BY seen) - lead(amount) OVER (ORDER BY seen)", LEAK2),
        ("lag(amount) OVER (ORDER BY seen) - lag(amount) OVER (ORDER BY k)", UNKNOWN),
        ("sum(amount) FILTER (WHERE k = 1) OVER (PARTITION BY customer)", UNKNOWN),
        ("sum(amount) OVER (ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)", UNKNOWN),
        ("lag(amount) OVER (ORDER BY seen) + (SELECT 1)", UNKNOWN),
    ],
)
def test_windows_inside_expressions(value: str, expected: CheckVerdict) -> None:
    query = (
        f"WITH h AS (SELECT customer, seen, {value} AS w FROM p) SELECT e.id, h.w AS v "
        "FROM ex e LEFT JOIN h ON h.customer = e.customer AND h.seen <= e.cut"
    )
    [finding] = check(query, SETTINGS).joins
    assert finding.verdict is expected


@pytest.mark.parametrize(
    "comment",
    [
        'leakcheck: ignore LEAK004 reason="No such rule"',
        'leakcheck: ignore reason="No rule"',
        'leakcheck: skip LEAK001 reason="Wrong word"',
        "leakcheck",
    ],
)
def test_a_mistyped_waiver_is_reported(comment: str) -> None:
    query = f"SELECT e.id, p.amount FROM ex e -- {comment}\nJOIN p ON p.customer = e.customer"
    result = check(query, SETTINGS)
    assert result.exit_code == 1
    [waiver] = result.unused_waivers
    assert waiver.rule is None
    shown = check_text(result, "q.sql")
    assert (
        'q.sql:1: Waiver not understood. Write: -- leakcheck: ignore LEAK001 reason="..."' in shown
    )
    assert json.loads(check_json(result, "q.sql"))["unused_waivers"] == [
        {"rule": None, "line": 1, "reason": ""}
    ]


def test_an_ordinary_comment_about_leakcheck_is_not_a_waiver() -> None:
    query = "SELECT e.id FROM ex e -- see leakcheck: docs\n-- leakchecker runs in CI\n"
    assert check(query, SETTINGS).unused_waivers == []


def test_waiver_rule_names_ignore_case() -> None:
    query = """SELECT e.id, p.amount FROM ex e
-- LeakCheck: ignore leak001 reason="Frozen"
JOIN p ON p.customer = e.customer"""
    assert check(query, SETTINGS).exit_code == 0


@pytest.mark.parametrize(
    ("inner", "last", "expected"),
    [
        ("h.amount, h.nxt", "sum(nxt)", LEAK2),
        ("h.amount, h.nxt AS later", "sum(later)", LEAK2),
        ("h.amount, h.prev, h.nxt", "sum(prev)", UNKNOWN),  # looks ahead, but is dropped
        ("h.amount, h.prev", "sum(prev)", OK),
        ("h.*", "sum(nxt)", LEAK2),
    ],
)
def test_a_window_counts_only_if_it_reaches_the_result(
    inner: str, last: str, expected: CheckVerdict
) -> None:
    query = f"""
        WITH h AS (SELECT customer, seen, amount,
          lag(amount) OVER (PARTITION BY customer ORDER BY seen) AS prev,
          lead(amount) OVER (PARTITION BY customer ORDER BY seen) AS nxt FROM p),
        j AS (SELECT e.id, {inner} FROM ex e LEFT JOIN h
          ON h.customer = e.customer AND h.seen <= e.cut)
        SELECT id, {last} AS v FROM j GROUP BY id"""
    [finding] = check(query, SETTINGS).joins
    assert finding.verdict is expected
