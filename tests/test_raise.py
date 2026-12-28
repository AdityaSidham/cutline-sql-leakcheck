import pytest
from conftest import JOIN, SAFE, TABLES, Check, P, R, S, T, seen

from sql_leakcheck.config import TableName
from sql_leakcheck.lineage import key_use
from sql_leakcheck.models import ChangeKind, LeakcheckError, VerifyVerdict

RAISED = P % ", raise_column: amount"
MAX = JOIN.format(value="max(p.amount)", bound="")
# Example 1's late purchase is smaller than its history, so removing it leaves MAX unchanged.
HIDDEN = """
CREATE TABLE ex AS SELECT 1 AS id, 1 AS u, TIMESTAMP '2024-01-02' AS cut;
CREATE TABLE p AS SELECT u, amount::{type} AS amount, seen AS made, seen FROM (VALUES
  (1, {old}, TIMESTAMP '2024-01-01'), (1, {late}, TIMESTAMP '2024-01-03')) v(u, amount, seen);
"""


def hidden(kind: str = "DOUBLE", old: str = "10", late: str = "5") -> str:
    return HIDDEN.format(type=kind, old=old, late=late)


def test_max_leak_needs_a_raise(run: Check) -> None:
    result = run(MAX, P % "", sql=hidden())
    assert result.verdict is VerifyVerdict.NO_LEAK_EXPOSED
    assert (
        "Value changes skipped: no raise_column configured, so leaks hidden by MAX() or MIN() "
        "were not tested." in result.notes
    )
    result = run(MAX, RAISED, sql=hidden())
    assert result.verdict is VerifyVerdict.LEAK_EXPOSED
    [witness] = result.witnesses
    assert (witness.difference.baseline, witness.difference.changed) == ("10.0", "21.0")
    assert witness.change.describe() == "later-known p.amount values raised above the maximum"
    assert result.coverage.kinds_of_change == 3


@pytest.mark.parametrize(
    ("kind", "old", "changed"),
    [
        ("DOUBLE", "5", "-1.0"),
        ("TINYINT", "-127", "-128"),
        ("DECIMAL(5, 2)", "-999.98", "-999.99"),
        ("UTINYINT", "5", "0"),
    ],
)
def test_min_leak_needs_a_lower_value(run: Check, kind: str, old: str, changed: str) -> None:
    query = JOIN.format(value="min(p.amount)", bound="")
    sql = hidden(kind, old=old, late="10")
    assert run(query, P % "", sql=sql).verdict is VerifyVerdict.NO_LEAK_EXPOSED
    result = run(query, RAISED, sql=sql)
    assert result.verdict is VerifyVerdict.LEAK_EXPOSED
    [witness] = result.witnesses
    assert witness.change.kind is ChangeKind.LOWER
    assert witness.difference.changed == changed


def test_correct_min_survives_a_lower_value(run: Check) -> None:
    query = JOIN.format(value="min(p.amount)", bound="AND p.seen <= e.cut")
    assert (
        run(query, RAISED, sql=hidden(old="5", late="10")).verdict is VerifyVerdict.NO_LEAK_EXPOSED
    )


def test_unsigned_minimum_is_reported_and_other_experiments_continue(run: Check) -> None:
    query = JOIN.format(value="min(p.amount)", bound="AND p.seen <= e.cut")
    result = run(query, RAISED, sql=hidden("UTINYINT", old="0", late="10"))
    assert result.verdict is VerifyVerdict.NO_LEAK_EXPOSED
    assert result.coverage.kinds_of_change == 2
    assert result.notes == [
        "Assumed knowable at the cutoff: ex columns u. A label among them would not be detected.",
        "Lowering p.amount skipped: no finite UTINYINT value below its minimum could be stored.",
    ]


def test_correct_max_survives_a_raise(run: Check) -> None:
    query = JOIN.format(value="max(p.amount)", bound="AND p.seen <= e.cut")
    result = run(query, RAISED)
    assert result.verdict is VerifyVerdict.NO_LEAK_EXPOSED
    assert not any("skipped" in note for note in result.notes)


@pytest.mark.parametrize(
    ("kind", "old", "changed"),
    [
        ("DOUBLE", "1e16", "2e+16"),  # 1e16 + 1 == 1e16
        ("DECIMAL(5, 2)", "900", "901.00"),  # twice the maximum does not fit
        ("TINYINT", "100", "101"),
        ("INTEGER", "2000000000", "2000000001"),
        ("DOUBLE", "-7", "1.0"),
        ("HUGEINT", "12", "25"),
        ("UTINYINT", "9", "19"),
    ],
)
def test_raise_picks_a_value_that_fits(run: Check, kind: str, old: str, changed: str) -> None:
    result = run(MAX, RAISED, sql=hidden(kind, old, "-9" if old == "-7" else "5"))
    assert result.witnesses[0].difference.changed == changed


@pytest.mark.parametrize(
    ("kind", "old"),
    [
        ("DOUBLE", "1.7e308"),
        ("DOUBLE", "'infinity'::DOUBLE"),
        ("DOUBLE", "'nan'::DOUBLE"),
        ("FLOAT", "3e38"),
        ("DECIMAL(5, 2)", "999.99"),
        ("INTEGER", "2147483647"),
        ("BIGINT", "9223372036854775807"),
    ],
)
def test_raise_that_does_not_fit_is_inconclusive(run: Check, kind: str, old: str) -> None:
    result = run(MAX, RAISED, sql=hidden(kind, old))
    assert result.verdict is VerifyVerdict.INCONCLUSIVE
    assert result.exit_code == 2
    assert "no finite" in result.problems[0].reason


def test_nulls_after_the_cutoff_stay_null(run: Check) -> None:
    query = JOIN.format(value="count(p.amount)", bound="")
    result = run(query, RAISED, sql=hidden(late="NULL"))
    assert result.verdict is VerifyVerdict.NO_LEAK_EXPOSED  # raising it would have counted it
    assert "1 later-known NULL value(s) in p.amount were left unchanged." in result.notes
    assert "p.amount had no later-known values to change at any tested cutoff." in result.notes


def test_all_null_column(run: Check) -> None:
    result = run(MAX, RAISED, sql=hidden(old="NULL", late="NULL"))
    assert "p.amount has no values to raise or lower." in result.notes


def test_only_some_sources_configured(run: Check) -> None:
    query = "SELECT id, (SELECT count(*) FROM r) + (SELECT count(*) FROM p) AS v FROM ex"
    result = run(query, RAISED, R)
    assert any(
        note.startswith("Value changes skipped for r: no raise_column") for note in result.notes
    )


def test_failure_caused_by_a_raise_is_inconclusive(run: Check) -> None:
    query = JOIN.format(value="max(p.amount::TINYINT)", bound="")
    result = run(query, RAISED, sql=hidden(old="100"))
    assert result.verdict is VerifyVerdict.INCONCLUSIVE
    assert "the query failed" in result.problems[0].reason


def test_leak_wins_over_an_inconclusive_raise(run: Check) -> None:
    result = run(
        JOIN.format(value="sum(p.amount)", bound=""), RAISED, sql=hidden("INTEGER", "2147483647")
    )
    assert result.verdict is VerifyVerdict.LEAK_EXPOSED
    assert result.exit_code == 1
    assert "raising p.amount was not tested" in result.problems[0].reason


def test_raise_column_must_be_a_number(run: Check) -> None:
    with pytest.raises(LeakcheckError, match="must be a number"):
        run("SELECT id, 1 AS v FROM ex", S,
            "  q: {available_time: seen, known_by: available_time, raise_column: name}",
            sql=TABLES + "CREATE TABLE q AS SELECT 'a' AS name, TIMESTAMP '2024-01-01' AS seen;")  # fmt: skip


USED_AS_KEY = {
    "direct": "SELECT 1 FROM ex e JOIN p ON p.amount = e.u",
    "no alias": "SELECT 1 FROM ex JOIN p ON amount = id",
    "using": "SELECT 1 FROM ex e JOIN p USING (amount)",
    "natural": "SELECT 1 FROM ex e NATURAL JOIN p",
    "where": "SELECT 1 FROM ex e, p WHERE p.amount = e.u",
    "range join": "SELECT 1 FROM ex e JOIN p ON e.u >= p.amount",
    "expression": "SELECT 1 FROM ex e JOIN p ON p.amount::INT + 1 = e.u",
    "renamed in a CTE": "WITH q AS (SELECT amount AS k FROM p) SELECT 1 FROM ex e JOIN q ON q.k = e.u",
    "two CTEs": "WITH q AS (SELECT amount AS k FROM p), z AS (SELECT k + 1 AS j FROM q) "
    "SELECT 1 FROM ex e JOIN z ON z.j = e.u",
    "star CTE": "WITH q AS (SELECT * FROM p) SELECT 1 FROM ex e JOIN q ON q.AMOUNT = e.u",
    "column list": "WITH q(a, b) AS (SELECT u, amount FROM p) SELECT 1 FROM ex e JOIN q ON q.b = e.u",
    "derived table": "SELECT 1 FROM ex e JOIN (SELECT p.amount AS k FROM p) d ON d.k = e.u",
    "correlated": "SELECT (SELECT count(*) FROM p WHERE p.amount = e.u) FROM ex e",
    "in subquery": "SELECT 1 FROM ex e WHERE e.u IN (SELECT amount FROM p)",
    "in value": "SELECT 1 FROM ex e JOIN p ON p.amount IN (e.u, 3)",
    "between": "SELECT 1 FROM ex e JOIN p ON p.amount BETWEEN 0 AND e.u",
    "union": "WITH q AS (SELECT u AS k FROM ex UNION ALL SELECT amount FROM p) "
    "SELECT 1 FROM ex e JOIN q ON q.k = e.u",
    "lateral": "SELECT 1 FROM ex e, p, LATERAL (SELECT 1 FROM s WHERE s.k = p.amount) x",
    "nested correlated": "WITH q AS (SELECT u, amount AS k FROM p) SELECT (SELECT 1 FROM s WHERE "
    "s.k = q.k) FROM q",
    "having": "SELECT 1 FROM ex e JOIN p ON p.u = e.u GROUP BY e.u HAVING sum(p.amount) = e.u",
    "is not distinct": "SELECT 1 FROM ex e JOIN p ON p.amount IS NOT DISTINCT FROM e.u",
}
UNCLEAR = {
    "exclude": "WITH q AS (SELECT * EXCLUDE (u) FROM p) SELECT max(q.amount) FROM q",
    "rename": "WITH q AS (SELECT * RENAME (amount AS k) FROM p) SELECT max(q.k) FROM q",
    "star union": "WITH q AS (SELECT * FROM p UNION ALL SELECT * FROM p) SELECT max(amount) FROM q",
    "whole row": "SELECT max(p) FROM p",
    "columns()": "SELECT max(COLUMNS(*)) FROM p",
    "table column list": "SELECT max(b) FROM p AS q(a, b, c, d)",
    "recursive": "WITH RECURSIVE q AS (SELECT amount AS k FROM p UNION ALL SELECT k + 1 FROM q "
    "WHERE k < 5) SELECT max(k) FROM q",
    "scalar in CTE": "WITH q AS (SELECT (SELECT max(amount) FROM p) AS k FROM p) SELECT k FROM q",
    "not parsed": "SELECT FROM WHERE (",
}
NOT_A_KEY = {
    "aggregate": "SELECT max(p.amount) FROM ex e LEFT JOIN p ON p.u = e.u",
    "literal filter": "SELECT 1 FROM ex e JOIN p ON p.u = e.u AND p.amount > 100",
    "same name elsewhere": "SELECT 1 FROM ex e JOIN s ON s.amount = e.u JOIN p ON p.u = e.u",
    "CTE": "WITH q AS (SELECT u AS k, amount FROM p) SELECT max(q.amount) FROM ex e JOIN q ON q.k = e.u",
    "other schema": "SELECT 1 FROM ex e JOIN raw.p ON p.amount = e.u",
    "derived table": "SELECT max(d.a) FROM ex e JOIN (SELECT u, amount AS a FROM p) d ON d.u = e.u",
    "nested CTEs": "WITH a AS (SELECT u, amount FROM p), b AS (SELECT u, amount AS z FROM a) "
    "SELECT max(b.z) FROM ex e JOIN b ON b.u = e.u",
    "outer alias hidden": "WITH q AS (SELECT u, amount FROM p) SELECT (SELECT 1 FROM s q WHERE "
    "q.amount = 3 AND q.u = q.k) FROM q",
    "root subquery": "SELECT (SELECT max(amount) FROM p WHERE p.u = e.u) FROM ex e",
    "shadowed": "WITH p AS (SELECT u, 1 AS amount FROM p) SELECT 1 FROM ex e JOIN p ON p.amount = e.u",
}


@pytest.mark.parametrize("name", USED_AS_KEY)
def test_key_columns_are_refused(name: str) -> None:
    assert key_use(USED_AS_KEY[name], "p", "amount") is not None


@pytest.mark.parametrize("name", UNCLEAR)
def test_unclear_columns_are_refused(name: str) -> None:
    assert "could not be traced" in str(key_use(UNCLEAR[name], "p", "amount"))


@pytest.mark.parametrize("name", NOT_A_KEY)
def test_plain_values_are_allowed(name: str) -> None:
    assert key_use(NOT_A_KEY[name], "p", "amount") is None


def test_key_refusal_reaches_the_result_and_removal_still_runs(run: Check) -> None:
    query = (
        "WITH q AS (SELECT u, amount AS k FROM p) "
        "SELECT e.id, count(q.k) AS v FROM ex e LEFT JOIN q ON q.k = e.u GROUP BY 1"
    )
    result = run(query, RAISED)
    assert result.verdict is VerifyVerdict.INCONCLUSIVE
    assert "changing p.amount was not tested: it is compared" in result.problems[0].reason
    assert result.coverage.experiments == 2
    leaky = run(MAX.replace("p.u = e.u", "p.u = e.u OR p.amount = e.u"), RAISED)
    assert leaky.exit_code == 1


def test_table_name_rules() -> None:
    assert TableName.parse("P").key == TableName.parse("main.p").key == ("main", "p")


def test_safe_query_with_all_sources(run: Check) -> None:
    assert seen(run(SAFE, RAISED, R, S)) == set()


def test_a_row_known_exactly_at_the_cutoff_is_never_raised(run: Check) -> None:
    exact = TABLES.replace(
        "TIMESTAMP '2023-12-29', TIMESTAMP '2023-12-29'", f"TIMESTAMP '2023-12-29', TIMESTAMP '{T}'"
    )
    query = JOIN.format(value="coalesce(max(p.amount), 0)", bound="AND p.seen <= e.cut")
    result = run(query, P % ", raise_column: amount", sql=exact)
    assert result.verdict is VerifyVerdict.NO_LEAK_EXPOSED
    assert result.coverage.kinds_of_change == 3
