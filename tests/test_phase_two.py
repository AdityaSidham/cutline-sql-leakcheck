"""Check the rule IDs and scope boundaries behind the Phase 2 score."""

import pytest
from answer_key import (
    CONFIG,
    asof,
    bounded_window,
    chained,
    preaggregate,
    separate_features,
    source_window,
    union,
    window,
)

from sql_leakcheck.config import parse_config
from sql_leakcheck.models import CheckVerdict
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
