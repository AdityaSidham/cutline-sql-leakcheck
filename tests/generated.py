"""Random queries over every shape the static rules decide, and an oracle to judge them.

``build`` takes a ``pick`` function, so Hypothesis and a plain random generator can both drive it.
The oracle is separate from ``verify`` on purpose. It also compares queries that drop examples,
which ``verify`` refuses to judge.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence

import duckdb

Pick = Callable[[Sequence[str]], str]

SETUP = """
CREATE TABLE ex AS SELECT i AS id, (i % 5) + 1 AS customer, i % 2 AS k,
  TIMESTAMP '2024-01-05' + to_hours((i * 37) % 300) AS cut FROM range(1, 21) t(i);
CREATE TABLE p AS SELECT (i % 6) + 1 AS customer, ((i * 7919) % 1009)::INTEGER AS amount,
  i % 2 AS k, made, made + to_hours((i * 13) % 90 + 1) AS seen
  FROM (SELECT i, TIMESTAMP '2024-01-01' + to_minutes((i * 7727) % 25000) AS made
        FROM range(1, 121) t(i));
"""
# Many cutoffs, long delays and a customer who starts late, so that nearly every real leak shows.
DENSE = """
CREATE TABLE ex AS SELECT i AS id, (i % 5) + 1 AS customer, (i // 5) % 2 AS k,
  TIMESTAMP '2024-01-02' + to_hours(i * 5) AS cut FROM range(1, 101) t(i);
CREATE TABLE p AS SELECT customer, amount, k, made, made + to_hours((i * 29) % 150 + 1) AS seen
  FROM (SELECT i, (i % 6) + 1 AS customer, ((i * 7919) % 1009)::INTEGER AS amount, (i // 6) % 2 AS k,
          TIMESTAMP '2024-01-01' + to_minutes((i * 7727) % 28000)
            + CASE WHEN i % 6 = 4 THEN INTERVAL 9 DAY ELSE INTERVAL 0 DAY END AS made
        FROM range(1, 361) t(i));
"""
CONFIG = """
version: 1
examples: {table: ex, id: id, cutoff: cut}
sources:
  p: {event_time: made, available_time: seen, known_by: available_time}
"""

GOOD = (
    "{t} <= e.cut",
    "e.cut > {t}",
    "{t} BETWEEN e.cut - INTERVAL 5 DAY AND e.cut",
    "{t}::DATE < e.cut::DATE",
    "{t} <= date_trunc('day', e.cut)",
    "{t} <= e.cut - INTERVAL 6 HOUR",
    "{t} + INTERVAL 1 DAY <= e.cut",
    "{t} > e.cut - INTERVAL 5 DAY AND {t} <= e.cut",
    "{t} >= e.cut - INTERVAL 5 DAY AND {t} < date_trunc('day', e.cut)",
    "{m} <= e.cut AND {t} <= e.cut",
)
BAD = (
    "",
    "{m} <= e.cut",
    "{t}::DATE <= e.cut::DATE",
    "{t} <= e.cut + INTERVAL 2 DAY",
    "{t} - INTERVAL 2 DAY <= e.cut",
    "{t} BETWEEN e.cut - INTERVAL 5 DAY AND e.cut + INTERVAL 5 DAY",
    "{t} >= e.cut",
    "NOT ({t} > e.cut + INTERVAL 1 DAY)",
    "{m} <= e.cut AND {t}::DATE <= e.cut::DATE",
    "{m} BETWEEN e.cut - INTERVAL 5 DAY AND e.cut",
    "{m} > e.cut - INTERVAL 5 DAY AND {m} <= e.cut",
    "{t} > e.cut - INTERVAL 5 DAY",
    "{m} <= e.cut - INTERVAL 1 HOUR",
    "{m}::DATE < e.cut::DATE",
)
WINDOWS = (
    "lag({v}) OVER (PARTITION BY {c} ORDER BY {o})",
    "lead({v}) OVER (PARTITION BY {c} ORDER BY {o})",
    "lag({v}, 0) OVER (PARTITION BY {c} ORDER BY {o})",
    "row_number() OVER (PARTITION BY {c} ORDER BY {o})",
    "rank() OVER (ORDER BY {o})",
    "sum({v}) OVER (PARTITION BY {c} ORDER BY {o})",
    "max({v}) OVER (PARTITION BY {c} ORDER BY {o} ROWS BETWEEN 2 PRECEDING AND CURRENT ROW)",
    "max({v}) OVER (PARTITION BY {c} ORDER BY {o} ROWS BETWEEN CURRENT ROW AND 2 FOLLOWING)",
    "min({v}) OVER (PARTITION BY {c} ORDER BY {o} ROWS BETWEEN 3 PRECEDING AND 1 PRECEDING)",
    "count(*) OVER (PARTITION BY {c} ORDER BY {o} RANGE UNBOUNDED PRECEDING)",
    "sum({v}) OVER (PARTITION BY {c})",
    "first_value({v}) OVER (PARTITION BY {c} ORDER BY {o})",
    "{v} + sum({v}) OVER (PARTITION BY {c})",
    "{v} - lag({v}) OVER (PARTITION BY {c} ORDER BY {o})",
    "coalesce(lead({v}) OVER (PARTITION BY {c} ORDER BY {o}), {v})",
    "lag({v}) OVER (PARTITION BY {c} ORDER BY {o}) + max({v}) OVER (PARTITION BY {c} ORDER BY {o})",
    "max({v}) OVER ()",
)


def _bound(pick: Pick, t: str, m: str) -> str:
    return pick(pick((GOOD, GOOD, BAD))).format(t=t, m=m)  # type: ignore[arg-type]


def _and(*parts: str) -> str:
    return "".join(f" AND {part}" for part in parts if part)


def _source(pick: Pick) -> tuple[str, str, str, str]:
    """An optional CTE chain, the name to read, and what it calls the arrival and event times."""
    kind = pick(("", "", "", "one", "two", "star"))
    if not kind:
        return "", "p", "seen", "made"
    head = "q AS (SELECT customer, k, amount, seen AS arrived, made AS happened FROM p)"
    if kind == "one":
        return head, "q", "arrived", "happened"
    if kind == "star":
        return head + ", r AS (SELECT * FROM q)", "r", "arrived", "happened"
    swapped = "r AS (SELECT customer, k, amount, happened AS seen, arrived AS z FROM q)"
    return f"{head}, {swapped}", "r", "z", "seen"


def _feature(pick: Pick, table: str, t: str, m: str) -> str:
    """One row or more per example, from one join."""
    method = pick(("LEFT JOIN", "LEFT JOIN", "LEFT JOIN", "JOIN", "ASOF LEFT JOIN", "ASOF JOIN"))
    on, where = "", ""
    if method.startswith("ASOF"):
        on = _and(pick((f"e.cut >= p.{t}", f"e.cut >= p.{m}", f"e.cut > p.{t}", f"e.cut <= p.{t}")))
        forward = "<=" in on  # no row could also pass a bound in WHERE
        where = "" if forward or not pick(("", "where")) else _bound(pick, f"p.{t}", f"p.{m}")
    elif pick(("on", "on", "where")) == "on":
        on = _and(_bound(pick, f"p.{t}", f"p.{m}"))
    else:
        where = _bound(pick, f"p.{t}", f"p.{m}")
    extra = pick(("", "", "", " AND p.k = 1", " AND p.k = e.k"))
    body = f"FROM ex e {method} {table} p ON p.customer = e.customer{on}{extra}"
    body += f" WHERE {where}" if where else ""
    value = pick(("sum(p.amount)", "count(p.amount)", "max(p.amount)", "min(p.amount)"))
    order = pick((f"p.{t}", f"p.{t} DESC", f"p.{m} DESC", "p.amount"))
    part = pick(("e.id", "e.id", "e.customer", "e.id, p.k"))
    shape = pick(("group", "group", "group", "rows", "qualify", "on", "window", "limit"))
    if shape == "group":
        return f"SELECT e.id, {value} AS v {body} GROUP BY e.id"
    if shape == "rows":
        return f"SELECT {pick(('', 'DISTINCT '))}e.id, p.amount AS v {body}"
    if shape == "on":
        key = pick(("e.id", "e.customer", "e.customer, e.id"))
        return f"SELECT DISTINCT ON ({key}) e.id, p.amount AS v {body} ORDER BY {key}, {order}, 2"
    if shape == "limit":
        return f"SELECT e.id, {value} AS v {body} GROUP BY e.id ORDER BY 2, 1 LIMIT 7"
    window = pick(WINDOWS).format(v="p.amount", c=part, o=f"{order}, p.amount")
    if shape == "qualify":
        window = f"row_number() OVER (PARTITION BY {part} ORDER BY {order}, p.amount)"
        return f"SELECT e.id, p.amount AS v {body} QUALIFY {window} = 1"
    return f"SELECT e.id, {window} AS v {body}"


def _joined(pick: Pick) -> str:
    head, table, t, m = _source(pick)
    first = _feature(pick, table, t, m)
    shape = pick(("plain", "plain", "step", "union", "features"))
    prefix = f"WITH {head} " if head else ""
    if shape == "plain":
        return prefix + first
    if shape == "union":
        return f"{prefix}({first}) UNION ALL ({_feature(pick, 'p', 'seen', 'made')})"
    comma = f"{head}, " if head else ""
    if shape == "step":
        last = pick(
            (
                "SELECT id, sum(v) AS v FROM a GROUP BY id",
                "SELECT id, v FROM a",
                "SELECT a.id, max(a.v) OVER (PARTITION BY a.id) AS v FROM a",
                "SELECT a.id, max(a.v) OVER () AS v FROM a",
                "SELECT id, v FROM a ORDER BY v, id LIMIT 5",
                "SELECT DISTINCT ON (v) id, v FROM a ORDER BY v, id",
                "SELECT id, (SELECT max(v) FROM a) AS v FROM a",
                "SELECT DISTINCT x.id, y.v FROM a x JOIN a y ON x.id <= y.id",
            )
        )
        return f"WITH {comma}a AS ({first}) {last}"
    second = _feature(pick, "p", "seen", "made")
    if pick(("", "examples")):
        one = pick(("a.id = e.id", "a.id = e.id", "a.id = e.id AND a.v > 3", "a.id <= e.id"))
        two = pick(("b.id = e.id", "b.id = a.id", "e.id = b.id", "b.id = e.customer"))
        shown = pick(("a.v, b.v AS w", "a.v + b.v AS w", "sum(a.v) OVER () AS w", "a.v"))
        tail = pick(("", "", "", " WHERE e.k = 1", " ORDER BY 2, 1 LIMIT 5"))
        kind = pick(("LEFT JOIN", "LEFT JOIN", "JOIN", "FULL JOIN"))
        return (
            f"WITH {comma}a AS ({first}), b AS ({second}) SELECT e.id, {shown} FROM ex e "
            f"LEFT JOIN a ON {one} {kind} b ON {two}{tail}"
        )
    join = pick(("LEFT JOIN b ON b.id = a.id", "JOIN b USING (id)", "LEFT JOIN b ON b.v = a.v"))
    tail = pick(("", "", " ORDER BY 2, 1, 3 LIMIT 5", " WHERE b.v > 3"))
    return f"WITH {comma}a AS ({first}), b AS ({second}) SELECT a.id, a.v, b.v AS w FROM a {join}{tail}"


def _scalar(pick: Pick) -> str:
    bound = _bound(pick, "p.seen", "p.made")
    value = pick(
        (
            "sum(p.amount)",
            "min(p.amount)",
            "count(*)",
            "sum(amount)",
            "coalesce(max(p.amount), 0)",
            "max(CASE WHEN p.seen <= e.cut THEN p.amount END)",
            "sum(p.amount) FILTER (WHERE p.seen <= e.cut)",
            "p.amount|p.seen DESC",
            "p.amount|p.made DESC",
            "p.amount|p.seen",
        )
    )
    value, _, order = value.partition("|")
    tail = f" ORDER BY {order}, p.amount LIMIT 1" if order and pick(("", "tie")) else ""
    tail = tail or (f" ORDER BY {order} LIMIT 1" if order else "")
    if pick(("", "", "bare")):
        bound = bound.replace("p.", "")
    match = pick(
        ("p.customer = e.customer", "p.customer = e.customer", "p.k = 1", "customer <= e.k")
    )
    query = f"(SELECT {value} FROM p WHERE {match}{_and(bound)}{tail})"
    query = pick(
        ("{}", "{}", "coalesce({}, 0)", "e.k + {}", "CASE WHEN e.k = 1 THEN {} END")
    ).format(query)
    outer = pick(("", "", "", " ORDER BY v, e.id LIMIT 6", " WHERE e.k = 1"))
    start = pick(("SELECT", "SELECT", "SELECT", "SELECT DISTINCT ON (e.customer)"))
    if start != "SELECT":
        outer = " ORDER BY e.customer, v, e.id"
    return f"{start} e.id, {query} AS v FROM ex e{outer}"


def _source_window(pick: Pick) -> str:
    def window() -> str:
        order = pick(("seen", "seen", "seen DESC", "made", "made DESC"))
        return pick(WINDOWS).format(v="amount", c="customer", o=order)

    head = f"h AS (SELECT customer, amount, seen, made, {window()} AS w1, {window()} AS w2 FROM p)"
    table = "h"
    if pick(("", "", "again")):
        head, table = head + ", g AS (SELECT * FROM h)", "g"
    bound = _bound(pick, "h.seen", "h.made")
    use = pick(("", "", "", " AND h.w2 % 2 = 1", " AND h.w2 % 5 > 1", " AND w2 % 3 = 0"))
    body = f"FROM ex e LEFT JOIN {table} h ON h.customer = e.customer{_and(bound)}{use}"
    tail = pick(
        (
            "SELECT e.id, sum(h.w1) AS v {b} GROUP BY e.id",
            "SELECT e.id, sum(h.amount) AS v {b} GROUP BY e.id",
            "SELECT e.id, sum(h.w1) AS v, sum(w2) AS w {b} GROUP BY e.id",
            "SELECT e.id, h.w1 AS v {b} WHERE h.w2 % 5 > 1",
            "SELECT e.id, sum(h.w1) AS v {b} GROUP BY e.id HAVING sum(h.w2) % 3 > 0",
            "SELECT e.id, h.w1 AS v, h.* {b}",
            "SELECT e.id, h.w1 AS v {b} QUALIFY row_number() OVER (PARTITION BY e.id ORDER BY h.w2 % 7, h.amount) = 1",
        )
    )
    return f"WITH {head} " + tail.format(b=body)


def _point_window(pick: Pick) -> str:
    clock = pick(("seen", "seen", "made"))
    order = pick(("t", "t", "t DESC"))
    amount = pick(
        (
            "amount",
            "amount",
            "amount",
            "amount + 1",
            "lead(amount) OVER (PARTITION BY customer ORDER BY seen)",
            "(sum(amount) OVER (PARTITION BY customer))::INTEGER",
        )
    )
    window = pick(WINDOWS).format(v="amount", c="customer", o=order)
    if pick(("", "nulls")):
        window = window.replace("lag(amount)", "lag(amount IGNORE NULLS)")
        window = window.replace("lead(amount)", "lead(amount IGNORE NULLS)")
    return (
        f"WITH points AS (SELECT customer, {clock} AS t, {amount} AS amount, false AS prediction, "
        "NULL::INTEGER AS id FROM p UNION ALL "
        "SELECT customer, cut, NULL::INTEGER, true, id FROM ex), "
        f"features AS (SELECT *, {window} AS v FROM points) "
        "SELECT id, v FROM features WHERE prediction"
    )


def _total(pick: Pick) -> str:
    value = pick(("sum(amount)", "avg(amount)", "count(*)", "min(amount)"))
    where = pick(("", "", " WHERE k = 1", " WHERE seen <= TIMESTAMP '2024-01-01'"))
    group = pick(("customer", "customer", "customer, k"))
    bound = pick(("", "", "", "h.last <= e.cut", "h.last < e.cut", "h.first <= e.cut"))
    shown = pick(
        ("h.v", "v", "coalesce(h.v, 0)", "e.customer", "CASE WHEN h.last <= e.cut THEN h.v END")
    )
    return (
        f"WITH h AS (SELECT {group}, {value} AS v, max(seen) AS last, min(seen) AS first FROM p"
        f"{where} GROUP BY {pick((group, 'ALL'))}) SELECT e.id, {shown} AS v FROM ex e "
        + (
            f"LEFT JOIN h ON h.customer = e.customer{_and(bound)}"
            if bound
            else "LEFT JOIN h USING (customer)"
        )
    )


SHAPES = {
    "joined": _joined,
    "scalar": _scalar,
    "source_window": _source_window,
    "point_window": _point_window,
    "total": _total,
}


def build(pick: Pick, shape: str) -> str:
    return SHAPES[shape](pick)


class Oracle:
    """Whether hiding or altering later-known rows changes any row of an affected example."""

    def __init__(self, setup: str = SETUP) -> None:
        self._db = duckdb.connect(config={"threads": "1"})
        self._db.execute("CREATE SCHEMA real; SET schema = 'real';" + setup)
        self._db.execute("SET schema = 'main'; CREATE VIEW ex AS SELECT * FROM real.ex")
        self._cutoffs = [
            str(cut)
            for (cut,) in self._db.execute("SELECT DISTINCT cut FROM real.ex ORDER BY 1").fetchall()
        ]

    def _view(self, select: str = "*", tail: str = "") -> None:
        self._db.execute(f"CREATE OR REPLACE VIEW p AS SELECT {select} FROM real.p {tail}")

    def _run(self, query: str, cutoff: str) -> Counter[tuple[object, ...]]:
        rows = self._db.execute(
            f"SELECT q.* FROM ({query}) q WHERE q.id IN "
            f"(SELECT id FROM real.ex WHERE cut = TIMESTAMP '{cutoff}')"
        ).fetchall()
        return Counter(rows)

    def leaks(self, query: str) -> bool:
        self._view()
        before = {cutoff: self._run(query, cutoff) for cutoff in self._cutoffs}
        for cutoff in self._cutoffs:
            late = f"seen > TIMESTAMP '{cutoff}'"
            for select, tail in (
                ("*", f"WHERE NOT ({late})"),
                (f"* REPLACE (CASE WHEN {late} THEN 5000 ELSE amount END AS amount)", ""),
                (f"* REPLACE (CASE WHEN {late} THEN -5000 ELSE amount END AS amount)", ""),
            ):
                self._view(select, tail)
                if self._run(query, cutoff) != before[cutoff]:
                    return True
        return False
