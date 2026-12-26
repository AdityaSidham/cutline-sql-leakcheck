"""The five demo queries, asserted exactly. This is what keeps CI honest."""

import json
from pathlib import Path

import pytest

from sql_leakcheck.cli import main
from sql_leakcheck.demo import DATABASE, EXPECTED, write_demo

CUTOFF = "2024-01-02 09:00:00"
FIXED = [("example", ["1"]), ("feature", "spend"), ("baseline", "60.0"), ("changed", "10.0")]


@pytest.fixture(scope="module")
def demo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    folder = tmp_path_factory.mktemp("demo") / "files"
    write_demo(folder)
    return folder


def run(capsys: pytest.CaptureFixture[str], *arguments: object) -> tuple[int, dict]:
    code = main([*map(str, arguments), "--format", "json"])
    output = json.loads(capsys.readouterr().out)
    assert output["exit_code"] == code
    return code, output


@pytest.mark.parametrize(
    ("name", "code", "verdict", "line", "message"),
    [
        ("01_missing_bound", 1, "LEAK001", 6, "has no time bound"),
        (
            "02_late_arrival",
            1,
            "LEAK001",
            11,
            "bounded on event time, but this source is known by ingested_at",
        ),
        ("03_correct", 0, "NO FINDING", 11, "This covers this join only"),
        ("04_drops_no_history", 0, "NO FINDING", 6, "This covers this join only"),
        ("05_membership", 2, "NOT ANALYZED", 7, "also used on line 5"),
    ],
)
def test_check(
    demo: Path,
    capsys: pytest.CaptureFixture[str],
    name: str,
    code: int,
    verdict: str,
    line: int,
    message: str,
) -> None:
    query = demo / "queries" / f"{name}.sql"
    found, output = run(capsys, "check", query)
    [join] = output["joins"]
    assert (found, join["verdict"], join["line"], join["column"]) == (code, verdict, line, 1)
    assert "JOIN" in query.read_text().splitlines()[line - 1]
    assert message in join["message"]
    assert ("dropped" in str(join["note"])) == (name == "04_drops_no_history")


@pytest.mark.parametrize(
    ("name", "code", "verdict", "witness", "affected"),
    [
        ("01_missing_bound", 1, "LEAK EXPOSED", FIXED, {"spend": 2}),
        ("02_late_arrival", 1, "LEAK EXPOSED", FIXED, {"spend": 1}),
        ("03_correct", 0, "NO LEAK EXPOSED", None, {}),
        ("04_drops_no_history", 2, "ROW COVERAGE ERROR", None, {}),
        (
            "05_membership",
            1,
            "LEAK EXPOSED",
            [("example", ["2"]), ("feature", None), ("row_disappeared", True)],
            {"row disappears": 1},
        ),
    ],
)
def test_verify(
    demo: Path,
    capsys: pytest.CaptureFixture[str],
    name: str,
    code: int,
    verdict: str,
    witness: list | None,
    affected: dict,
) -> None:
    query = demo / "queries" / f"{name}.sql"
    found, output = run(capsys, "verify", query, "--db", demo / DATABASE)
    assert (found, output["verdict"], output["affected_examples"]) == (code, verdict, affected)
    if witness is None:
        assert output["witnesses"] == []
    else:
        first = output["witnesses"][0]
        assert (
            first.items()
            >= dict([*witness, ("cutoff", CUTOFF), ("sources", ["purchases"])]).items()
        )


def test_correct_query_keeps_the_customer_without_history(demo: Path) -> None:
    import duckdb

    with duckdb.connect(str(demo / DATABASE), read_only=True) as connection:
        query = (demo / "queries" / "03_correct.sql").read_text()
        assert sorted(connection.execute(query).fetchall()) == [(1, 10.0), (2, 0.0)]


def test_demo_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    folder = tmp_path / "with space" / "demo"
    assert main(["demo", "--dir", str(folder)]) == 0
    output = capsys.readouterr().out
    assert all(f"=== {name}.sql" in output for name in EXPECTED)
    assert "All 5 queries gave the expected results." in output
    assert f"--db '{folder / DATABASE}'" in output
    assert main(["demo", "--dir", str(folder)]) == 2  # never overwrites
    assert "not an empty folder" in capsys.readouterr().err


def test_demo_into_an_unusable_place(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "file").write_text("x")
    assert main(["demo", "--dir", str(tmp_path / "file" / "demo")]) == 2
    error = capsys.readouterr().err
    assert "cannot write the demo to" in error
    assert "internal error" not in error


@pytest.mark.parametrize(
    ("inside", "start"), [("1", "  uv run sql-leakcheck verify"), ("", "  sql-leakcheck verify")]
)
def test_demo_suggests_a_command_that_works(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    inside: str,
    start: str,
) -> None:
    monkeypatch.delenv("UV_RUN_RECURSION_DEPTH", raising=False)
    if inside:
        monkeypatch.setenv("UV_RUN_RECURSION_DEPTH", inside)
    assert main(["demo", "--dir", str(tmp_path / "demo")]) == 0
    assert "\n" + start in capsys.readouterr().out


def test_demo_fails_if_a_result_changes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(EXPECTED, "03_correct", EXPECTED["01_missing_bound"])
    assert main(["demo"]) == 2
    assert "Some results are not the expected ones." in capsys.readouterr().out
