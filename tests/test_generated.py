"""Random queries over every supported shape, judged by actually running them."""

from __future__ import annotations

import random

import generated
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from sql_leakcheck.config import parse_config
from sql_leakcheck.static_rule import check

SETTINGS = parse_config(generated.CONFIG)
SMALL, DENSE = generated.Oracle(), generated.Oracle(generated.DENSE)


@pytest.mark.parametrize("shape", generated.SHAPES)
@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(data=st.data())
def test_no_false_pass(shape: str, data: st.DataObject) -> None:
    query = generated.build(lambda options: data.draw(st.sampled_from(options)), shape)
    if check(query, SETTINGS).exit_code == 0:
        assert not SMALL.leaks(query), "NO FINDING, but later-known rows change the result"


def test_false_alarms_are_rare() -> None:
    """A random filter can cancel a real leak, so this allows a few and uses a fixed seed."""
    pick = random.Random(2026)
    decided, wrong = 0, []
    for index in range(250):
        query = generated.build(pick.choice, list(generated.SHAPES)[index % len(generated.SHAPES)])
        code = check(query, SETTINGS).exit_code
        decided += code != 2
        if code == 1 and not SMALL.leaks(query) and not DENSE.leaks(query):
            wrong.append(query)
    assert decided >= 100
    assert len(wrong) <= decided * 0.03, wrong


def test_the_oracle_tells_leaks_apart() -> None:
    query = "SELECT e.id, sum(p.amount) AS v FROM ex e LEFT JOIN p ON p.customer = e.customer {} GROUP BY e.id"
    for oracle in (SMALL, DENSE):
        assert oracle.leaks(query.format(""))
        assert oracle.leaks(query.format("AND p.made <= e.cut"))
        assert not oracle.leaks(query.format("AND p.seen <= e.cut"))
