import random
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import duckdb
import pytest
from conftest import JOIN, SAFE, TABLES, Check, P, R, S, make_config, seen

from sql_leakcheck.guard import CLOCK_NAMES
from sql_leakcheck.models import ChangeKind, LeakcheckError, VerifyVerdict
from sql_leakcheck.verify import Cutoff, Experiment, _sample, _Verifier, verify

SUM = "coalesce(sum(p.amount), 0)"


def test_only_each_examples_own_cutoff_is_compared(run: Check) -> None:
    result = run(JOIN.format(value=SUM, bound=""))
    assert seen(result) == {("1", "v"), ("2", "v"), ("3", "v")}
    assert {(w.difference.example[0], w.cutoff[:10]) for w in result.witnesses} == {
        ("1", "2024-01-02"),
        ("2", "2024-01-02"),
        ("3", "2024-01-05"),
    }
    first = result.witnesses[0].difference
    assert (first.example, first.baseline, first.changed) == (("1",), "65.0", "10.0")


def test_event_time_and_availability_clocks_disagree(run: Check) -> None:
    query = JOIN.format(value=SUM, bound="AND p.made <= e.cut")
    late = run(query)
    assert seen(late) == {("1", "v")}
    instant = run(query, "  p: {event_time: made, available_time: seen, known_by: event_time}")
    assert instant.verdict is VerifyVerdict.NO_LEAK_EXPOSED
    assert "p: known by event time (made); assumes rows arrive instantly." in instant.notes


@pytest.mark.parametrize(
    ("bound", "leaks"),
    [
        ("AND p.seen <= e.cut", False),
        ("AND p.seen < e.cut", False),
        ("AND e.cut >= p.seen", False),
        ("AND NOT (p.seen > e.cut)", False),
        ("AND p.seen::DATE < e.cut::DATE", False),
        ("AND p.seen BETWEEN e.cut - INTERVAL 30 DAY AND e.cut", False),
        ("AND p.seen BETWEEN e.cut AND e.cut + INTERVAL 1 DAY", True),
        ("AND p.seen <= e.cut + INTERVAL 1 DAY", True),
        ("AND (p.seen <= e.cut OR p.amount > 40)", True),
        ("AND p.seen >= e.cut", True),
        ("AND NOT (p.seen <= e.cut)", True),
    ],
)
def test_bounds(run: Check, bound: str, leaks: bool) -> None:
    result = run(JOIN.format(value=SUM, bound=bound))
    assert (result.verdict is VerifyVerdict.LEAK_EXPOSED) is leaks
    assert result.exit_code == (1 if leaks else 0)


# Times


def test_null_known_by_anywhere_stops_the_run(run: Check) -> None:
    sql = TABLES + "INSERT INTO p VALUES (99, 1, TIMESTAMP '2020-01-01', NULL);"
    with pytest.raises(LeakcheckError, match=r"'p' has 1 row\(s\) with no seen"):
        run(SAFE, sql=sql)
    query = "SELECT e.id, count(r.u) AS v FROM ex e LEFT JOIN r ON r.u = e.u AND r.seen <= e.cut GROUP BY 1"
    assert run(query, sql=sql).exit_code == 0  # p is not used, so it does not matter


@pytest.mark.parametrize(
    "kind", ["DATE", "TIMESTAMPTZ", "TIMESTAMP_S", "TIMESTAMP_MS", "TIMESTAMP_NS", "VARCHAR"]
)
def test_mismatched_time_types_are_refused(run: Check, kind: str) -> None:
    with pytest.raises(
        LeakcheckError, match=r"'p\.seen' is .*, but the cutoff 'ex\.cut' is TIMESTAMP\."
    ):
        run(SAFE, sql=TABLES + f"ALTER TABLE p ALTER seen TYPE {kind};")
    with pytest.raises(LeakcheckError):
        run(SAFE, sql=TABLES + f"ALTER TABLE ex ALTER cut TYPE {kind};")


@pytest.mark.parametrize(
    "kind", ["DATE", "TIMESTAMPTZ", "TIMESTAMP_S", "TIMESTAMP_MS", "TIMESTAMP_NS"]
)
def test_matching_time_types_work(run: Check, kind: str) -> None:
    sql = TABLES + "".join(
        f"ALTER TABLE {t} ALTER {c} TYPE {kind};" for t, c in (("p", "seen"), ("ex", "cut"))
    )
    assert run(SAFE, P % "", sql=sql).exit_code == 0
    leak = run(JOIN.format(value=SUM, bound=""), P % "", sql=sql)
    assert leak.exit_code == 1
    assert any("rows dated the same day" in note for note in leak.notes) is (kind == "DATE")


def test_nanosecond_cutoffs_keep_their_precision(run: Check) -> None:
    sql = """
    CREATE TABLE ex AS SELECT 1 AS id, 1 AS u, '2024-01-02 00:00:00.000000100'::TIMESTAMP_NS AS cut;
    CREATE TABLE p AS SELECT 1 AS u, 1.0 AS amount, t::TIMESTAMP_NS AS made, t::TIMESTAMP_NS AS seen
    FROM (VALUES ('2024-01-02 00:00:00.000000100'), ('2024-01-02 00:00:00.000000101')) v(t);
    """
    assert run(SAFE, P % "", sql=sql).exit_code == 0
    result = run(JOIN.format(value="count(p.u)", bound=""), P % "", sql=sql)
    assert (result.witnesses[0].difference.baseline, result.witnesses[0].difference.changed) == (
        "2",
        "1",
    )
    assert result.witnesses[0].cutoff.endswith(".0000001")


# Volatile and order-dependent queries

KEYWORDS = ("current_date", "current_timestamp", "localtimestamp", "localtime", "current_time")
CLOCKS = [*KEYWORDS, *(f"{name}()" for name in sorted(CLOCK_NAMES) if name not in KEYWORDS)]


@pytest.mark.parametrize(
    "expression",
    [*CLOCKS, "NOW()", "age(e.cut)", "random()", "uuid()", "gen_random_uuid()"],
)
def test_volatile_queries_are_inconclusive(run: Check, expression: str) -> None:
    result = run(f"SELECT e.id, {expression} AS v FROM ex e")
    assert result.verdict is VerifyVerdict.INCONCLUSIVE
    assert result.exit_code == 2
    assert expression.split("(")[0].lower() in result.problems[0].reason


def test_volatile_parts_are_found_anywhere(run: Check) -> None:
    bound = "AND p.seen <= (SELECT now()::TIMESTAMP)"
    assert run(JOIN.format(value=SUM, bound=bound)).verdict is VerifyVerdict.INCONCLUSIVE
    sampled = "SELECT id, (SELECT count(*) FROM p USING SAMPLE 50%) AS v FROM ex"
    assert "sampling" in run(sampled).problems[0].reason


def test_similar_names_are_not_volatile(run: Check) -> None:
    query = "SELECT e.id, age(e.cut, TIMESTAMP '2024-01-01') AS v, e.u AS now FROM ex e"
    assert "reads no source" in run(query).problems[0].reason  # not rejected as volatile


TIES = """
CREATE TABLE ex AS SELECT u AS id, u, TIMESTAMP '2024-01-05' AS cut FROM (VALUES (1), (2)) v(u);
CREATE TABLE p AS SELECT u, x::DOUBLE AS amount, seen AS made, seen FROM (VALUES
  (1, 5, TIMESTAMP '2024-01-01'), (1, 7, TIMESTAMP '2024-01-01'), (1, 6, TIMESTAMP '2024-01-01'),
  (2, 1, TIMESTAMP '2024-01-02'), (2, 9, TIMESTAMP '2024-01-09')) v(u, x, seen);
"""
KNOWN = "(SELECT p.* FROM p JOIN ex ON ex.u = p.u AND p.seen <= ex.cut) q"
UNSTABLE = {
    "first": f"SELECT u AS id, first(amount) AS v FROM {KNOWN} GROUP BY u",
    "any_value": f"SELECT u AS id, any_value(amount) AS v FROM {KNOWN} GROUP BY u",
    "list": f"SELECT u AS id, list(amount) AS v FROM {KNOWN} GROUP BY u",
    "string_agg": f"SELECT u AS id, string_agg(amount::VARCHAR, ',') AS v FROM {KNOWN} GROUP BY u",
    "row_number tie": f"SELECT u AS id, amount AS v FROM {KNOWN} "
    "QUALIFY row_number() OVER (PARTITION BY u ORDER BY seen DESC) = 1",
    "limit": f"SELECT e.id, (SELECT amount FROM {KNOWN} LIMIT 1) AS v FROM ex e",
    "distinct on": f"SELECT DISTINCT ON (u) u AS id, amount AS v FROM {KNOWN} ORDER BY u, seen",
    "arg_max tie": f"SELECT u AS id, arg_max(amount, seen) AS v FROM {KNOWN} GROUP BY u",
    "asof tie": "SELECT e.id, p.amount AS v FROM ex e ASOF LEFT JOIN p ON p.u = e.u AND e.cut >= p.seen",
    "lag tie": "SELECT id, max(x) FILTER (WHERE amount = 5) AS v FROM (SELECT u AS id, amount, "
    f"lag(amount) OVER (PARTITION BY u ORDER BY seen) AS x FROM {KNOWN}) GROUP BY 1",
}  # fmt: skip
STABLE = {
    "sum": f"SELECT u AS id, sum(amount) AS v FROM {KNOWN} GROUP BY u",
    "max": f"SELECT u AS id, max(amount) AS v FROM {KNOWN} GROUP BY u",
    "row_number unique": f"SELECT u AS id, amount AS v FROM {KNOWN} "
    "QUALIFY row_number() OVER (PARTITION BY u ORDER BY seen, amount) = 1",
    "ordered list": f"SELECT u AS id, list(amount ORDER BY amount) AS v FROM {KNOWN} GROUP BY u",
    "bounded join": SAFE,
}


@pytest.mark.parametrize("name", UNSTABLE)
def test_order_dependent_queries_are_inconclusive(run: Check, name: str) -> None:
    result = run(UNSTABLE[name], P % "", sql=TIES)
    assert result.verdict is VerifyVerdict.INCONCLUSIVE
    assert "depends on row order" in result.problems[0].reason


@pytest.mark.parametrize("name", STABLE)
def test_stable_queries_are_tested(run: Check, name: str) -> None:
    assert run(STABLE[name], P % "", sql=TIES).verdict is VerifyVerdict.NO_LEAK_EXPOSED


def test_known_gap_middle_of_a_tie_passes_the_reverse_check(run: Check) -> None:
    """Documented in the README: reversing rows cannot reveal every tie."""
    query = (
        f"SELECT u AS id, max(amount) AS v FROM (SELECT * FROM {KNOWN} QUALIFY row_number() OVER "
        "(PARTITION BY u ORDER BY seen) = least(2, count(*) OVER (PARTITION BY u))) GROUP BY u"
    )
    assert run(query, P % "", sql=TIES).verdict is VerifyVerdict.NO_LEAK_EXPOSED


# Several sources

CANCEL = (
    "SELECT e.id, (SELECT count(*) FROM p WHERE p.u = e.u AND p.seen < TIMESTAMP '2024-01-04') "
    "- (SELECT count(*) FROM r WHERE r.u = e.u) AS v FROM ex e"
)
BOTH = (
    "SELECT e.id, EXISTS (SELECT 1 FROM p WHERE p.u = e.u AND p.seen > e.cut) "
    "OR EXISTS (SELECT 1 FROM r WHERE r.u = e.u) AS v, "
    "(SELECT count(*) FROM q WHERE q.seen <= e.cut) AS w FROM ex e"
)
Q = "  q: {available_time: seen, known_by: available_time}"
WITH_Q = TABLES + "CREATE TABLE q AS SELECT TIMESTAMP '2024-01-09' AS seen;"


def test_leaks_that_cancel_out_are_named_separately(run: Check) -> None:
    result = run(CANCEL)
    mine = [w.change for w in result.witnesses if w.difference.example == ("1",)]
    assert [(c.kind, c.sources) for c in mine] == [
        (ChangeKind.REMOVE, ("p",)),
        (ChangeKind.REMOVE, ("r",)),
    ]


def test_leak_that_needs_every_source_removed(run: Check) -> None:
    result = run(BOTH, P % "", R, Q, S, sql=WITH_Q)
    mine = [w.change for w in result.witnesses if w.difference.example == ("1",)]
    assert [(c.kind, c.sources) for c in mine] == [(ChangeKind.REMOVE_ALL, ("p", "r", "q"))]


def test_only_witness_experiments_are_rerun(run: Check) -> None:
    result = run(CANCEL)
    changes = {(w.cutoff_order, w.change) for w in result.witnesses}
    assert result.coverage.reruns == 1 + len(changes)
    assert result.coverage.reruns < 1 + result.coverage.experiments
    assert run(SAFE).coverage.reruns == 0


def test_unused_sources_are_not_run_alone(run: Check) -> None:
    assert run(SAFE).coverage.experiments == 2  # p at two cutoffs; r is never read


# Coverage


def many(count: int) -> str:
    return f"""
    CREATE TABLE ex AS SELECT i AS id, i % 5 AS u, TIMESTAMP '2024-01-01' + to_hours(i) AS cut
    FROM range({count}) t(i);
    CREATE TABLE p AS SELECT i % 5 AS u, 1.0 AS amount, TIMESTAMP '2024-01-01' + to_minutes(i * 45)
    AS made, made AS seen FROM range({count} + 40) t(i);
    """


def test_sampled_run_passes_and_reports_coverage(run: Check) -> None:
    result = run(SAFE, P % "", sql=many(60), max_cutoffs=7)
    cover = result.coverage
    assert result.verdict is VerifyVerdict.NO_LEAK_EXPOSED
    assert result.exit_code == 0
    assert (cover.cutoffs_tested, cover.cutoffs_testable, cover.cutoffs_total) == (7, 60, 60)
    assert (cover.examples_tested, cover.examples_total) == (7, 60)


def test_small_sets_run_every_cutoff_and_all_means_all(run: Check) -> None:
    assert run(SAFE, P % "", sql=many(60)).coverage.cutoffs_tested == 60
    assert run(SAFE, P % "", sql=many(230)).coverage.cutoffs_tested == 200
    cover = run(SAFE, P % "", sql=many(230), max_cutoffs=None).coverage
    assert cover.cutoffs_tested == cover.cutoffs_testable == 202
    assert cover.cutoffs_untestable == 28  # these are later than every purchase


@pytest.mark.parametrize("limit", [0, -1])
def test_bad_limit(run: Check, limit: int) -> None:
    with pytest.raises(LeakcheckError, match="at least 1"):
        run(SAFE, max_cutoffs=limit)


@pytest.mark.parametrize("size", [1, 2, 3, 10, 199, 200, 201, 612])
@pytest.mark.parametrize("limit", [1, 2, 7, 200])
def test_sample_is_even_and_keeps_the_ends(size: int, limit: int) -> None:
    cutoffs = [Cutoff(i, str(i), str(i)) for i in range(size)]
    chosen = [cutoff.order for cutoff in _sample(cutoffs, limit)]
    assert len(chosen) == len(set(chosen)) == min(size, limit)
    assert chosen == sorted(chosen)
    assert chosen[0] == 0
    if limit > 1:
        assert chosen[-1] == size - 1


def test_nothing_to_remove_is_not_a_pass(run: Check) -> None:
    early = TABLES.replace("TIMESTAMP '2024", "TIMESTAMP '2030", 3)
    result = run(SAFE, sql=early)
    assert result.verdict is VerifyVerdict.INCONCLUSIVE
    assert "nothing could be tested" in result.problems[0].reason
    unused = run("SELECT id, u AS v FROM ex")
    assert "reads no source with a known_by time" in unused.problems[0].reason


def test_error_only_after_removal_is_inconclusive(run: Check) -> None:
    query = "SELECT id, CASE WHEN (SELECT count(*) FROM p) < 4 THEN error('few') ELSE 1 END AS v FROM ex"
    assert run(query).verdict is VerifyVerdict.INCONCLUSIVE  # error() is marked volatile
    query = (
        "SELECT id, CASE WHEN (SELECT count(*) FROM p) < 4 THEN 'x'::INT ELSE 1 END AS v FROM ex"
    )
    with_cast = query.replace("'x'::INT", "(id::VARCHAR || 'x')::INT")
    result = run(with_cast)
    assert result.verdict is VerifyVerdict.INCONCLUSIVE
    assert "the query failed" in result.problems[0].reason


def test_cross_example_leaks_are_out_of_scope(run: Check) -> None:
    """Documented in the README: the examples table never changes."""
    query = (
        "SELECT e.id, lead(e.id) OVER (PARTITION BY e.u ORDER BY e.cut) AS v, "
        "(SELECT count(*) FROM p WHERE p.u = e.u AND p.seen <= e.cut) AS n FROM ex e"
    )
    result = run(query)
    assert result.exit_code == 0
    assert any("ex columns u" in note for note in result.notes)


# Known answers


def random_database(path: Path, seed: int) -> None:
    rng = random.Random(seed)
    start = datetime(2024, 1, 1)

    def moment(days: int) -> datetime:
        return start + timedelta(minutes=rng.randrange(days * 1440))

    examples = [(i, rng.randrange(20), moment(20)) for i in range(80)]
    rows = []
    for _ in range(700):
        made = moment(22)
        delay = timedelta(minutes=rng.choice([0, 0, 5, 300, 3000]))
        rows.append((rng.randrange(20), rng.randrange(1, 900) / 7, made, made + delay))
    with duckdb.connect(str(path)) as connection:
        connection.execute("CREATE TABLE ex (id INT, u INT, cut TIMESTAMP)")
        connection.execute("CREATE TABLE p (u INT, amount DOUBLE, made TIMESTAMP, seen TIMESTAMP)")
        connection.executemany("INSERT INTO ex VALUES (?, ?, ?)", examples)
        connection.executemany("INSERT INTO p VALUES (?, ?, ?, ?)", rows)


def answers(path: Path, query: str) -> dict[int, float]:
    with duckdb.connect(str(path), read_only=True) as connection:
        return dict(connection.execute(query).fetchall())


@pytest.mark.parametrize("seed", range(4))
@pytest.mark.parametrize(
    "bound",
    [
        "AND p.seen <= e.cut",
        "AND p.seen <= e.cut + INTERVAL 5 MINUTE",
        "AND p.seen <= e.cut + INTERVAL 1 HOUR",
        "AND p.seen <= e.cut + INTERVAL 1 DAY",
        "AND p.made <= e.cut",
    ],
)
def test_named_examples_match_the_truth_exactly(tmp_path: Path, seed: int, bound: str) -> None:
    path = tmp_path / "random.duckdb"
    random_database(path, seed)
    query = JOIN.format(value=SUM, bound=bound)
    truth, given = answers(path, SAFE), answers(path, query)
    leaking = {str(key) for key in truth if abs(truth[key] - given[key]) > 1e-6}
    result = verify(query, path, make_config(P % ""), None)
    assert {w.difference.example[0] for w in result.witnesses} == leaking
    assert result.exit_code == (1 if leaking else 0)


def test_differences_are_reproducible(database: Callable[..., Path]) -> None:
    path = database()
    first = verify(CANCEL, path, make_config())
    assert verify(CANCEL, path, make_config()) == first


# Confirmation reruns


def test_a_difference_that_does_not_repeat_is_not_a_leak(
    run: Check, monkeypatch: pytest.MonkeyPatch
) -> None:
    original, calls = _Verifier._run, []

    def once(self: _Verifier, experiment: Experiment) -> object:
        calls.append(experiment)
        outcome = original(self, experiment)
        if calls.count(experiment) > 1:
            outcome.differences.clear()
        return outcome

    monkeypatch.setattr(_Verifier, "_run", once)
    result = run(JOIN.format(value="coalesce(sum(p.amount), 0)", bound=""))
    assert (result.verdict, result.witnesses) == (VerifyVerdict.INCONCLUSIVE, [])
    assert "did not repeat" in result.problems[0].reason


def test_a_baseline_that_does_not_repeat_is_not_a_leak(
    run: Check, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = _Verifier._repeats
    monkeypatch.setattr(
        _Verifier, "_repeats", lambda self, label: label != "confirm" and original(self, label)
    )
    result = run(JOIN.format(value="coalesce(sum(p.amount), 0)", bound=""))
    assert (result.verdict, result.witnesses) == (VerifyVerdict.INCONCLUSIVE, [])
    assert "the baseline did not repeat" in result.problems[0].reason


def test_a_cutoff_equal_to_the_last_arrival_has_nothing_to_hide(run: Check) -> None:
    last = TABLES + "INSERT INTO ex VALUES (4, 2, TIMESTAMP '2024-01-06');"
    cover = run(SAFE, P % "", sql=last).coverage
    assert (cover.cutoffs_total, cover.cutoffs_testable, cover.cutoffs_tested) == (3, 2, 2)


def test_duplicates_outside_the_compared_group_do_not_matter(run: Check) -> None:
    # Hiding rows at the first cutoff leaves example 2 with a tie, but only example 1 is compared.
    tables = """
    CREATE TABLE ex AS SELECT * FROM (VALUES (1, 1, TIMESTAMP '2024-01-02'), (2, 2, TIMESTAMP '2024-01-05')) v(id, u, cut);
    CREATE TABLE p AS SELECT * FROM (VALUES (1, 5.0, TIMESTAMP '2024-01-01'), (2, 1.0, TIMESTAMP '2024-01-01'),
      (2, 2.0, TIMESTAMP '2024-01-01'), (2, 3.0, TIMESTAMP '2024-01-04')) v(u, amount, seen);
    """
    query = (
        "SELECT e.id, p.amount v FROM ex e JOIN p ON p.u = e.u AND p.seen = "
        "(SELECT max(x.seen) FROM p x WHERE x.u = e.u AND x.seen <= e.cut)"
    )
    result = run(query, "  p: {available_time: seen, known_by: available_time}", sql=tables)
    assert (result.verdict, result.problems) == (VerifyVerdict.NO_LEAK_EXPOSED, [])


# Changes below the float tolerance


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ("1e12 + coalesce(sum(p.amount), 0)", "1000000000065.0 became 1000000000010.0"),
        ("coalesce(sum(p.amount), 0) * 1e-12", "6.5e-11 became 1e-11"),
    ],
)
def test_a_change_below_the_tolerance_is_never_silent(run: Check, value: str, shown: str) -> None:
    result = run(JOIN.format(value=value, bound=""), P % "")
    assert result.verdict is VerifyVerdict.INCONCLUSIVE
    assert result.problems[0].reason.startswith(
        "3 float value(s) changed by less than the tolerance"
    )
    assert shown in result.problems[0].reason
    assert run(JOIN.format(value=value, bound="AND p.seen <= e.cut"), P % "").exit_code == 0


def test_a_last_digit_change_is_rounding_even_if_reversing_matches(run: Check) -> None:
    # Hiding rows makes DuckDB add the same floats in another order.
    tables = """
    CREATE TABLE ex AS SELECT i AS id, i % 4 AS u, TIMESTAMP '2024-01-10' + to_hours(i * 7) AS cut FROM range(8) t(i);
    CREATE TABLE p AS SELECT i % 4 AS u, 100.0 + pow(1.7, i) AS amount,
      TIMESTAMP '2024-01-08' + to_hours(i * 5 + (i % 4) * 9) AS seen FROM range(36) t(i);
    """
    query = "SELECT e.id, sum(p.amount) AS v FROM ex e LEFT JOIN p ON p.u = e.u AND p.amount > 0 AND p.seen <= e.cut GROUP BY e.id"
    result = run(query, "  p: {available_time: seen, known_by: available_time}", sql=tables)
    assert (result.verdict, result.problems) == (VerifyVerdict.NO_LEAK_EXPOSED, [])
    assert any("treated as rounding" in note for note in result.notes)


def test_rounding_noise_in_a_correct_query_still_passes(run: Check) -> None:
    tables = """
    CREATE TABLE ex AS SELECT i AS id, i % 3 AS u, TIMESTAMP '2024-01-01' + to_hours(i::INT) AS cut FROM range(60) t(i);
    CREATE TABLE p AS SELECT i % 3 AS u, sqrt(i) AS amount, TIMESTAMP '2023-12-30' + to_minutes(((i * 7919) % 9000)::INT) AS seen
    FROM range(3000) t(i);
    """
    for value in ("sum(p.amount)", "avg(p.amount)", "stddev(p.amount)"):
        result = run(
            JOIN.format(value=value, bound="AND p.seen <= e.cut"),
            "  p: {available_time: seen, known_by: available_time}",
            sql=tables,
        )
        assert (result.verdict, result.problems) == (VerifyVerdict.NO_LEAK_EXPOSED, [])
