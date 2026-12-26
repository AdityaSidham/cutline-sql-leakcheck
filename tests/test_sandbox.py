import hashlib
from collections.abc import Callable
from pathlib import Path

import duckdb
import pytest
from conftest import SAFE, TABLES, Check, make_config

from sql_leakcheck.models import LeakcheckError, VerifyVerdict
from sql_leakcheck.sandbox import Sandbox
from sql_leakcheck.verify import verify

Build = Callable[..., Path]


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("SELECT * FROM read_csv('/etc/hostname')", "read_csv"),
        ("SELECT * FROM read_text('/etc/hostname')", "read_text"),
        ("SELECT * FROM '/etc/hostname.csv'", "does not declare"),
        ("SELECT * FROM read_csv('http://127.0.0.1:9/x.csv')", "read_csv"),
        ("SELECT * FROM 'http://127.0.0.1:9/x.parquet'", "does not declare"),
        ("SELECT * FROM sqlite_scan('/x', 't')", "sqlite_scan"),
        ("SELECT * FROM query('SELECT random()')", "query"),
        ("SELECT * FROM query_table('p')", "query_table"),
        ("SELECT * FROM duckdb_databases()", "duckdb_databases"),
        ("SELECT * FROM glob('*')", "glob"),
        ("SELECT * FROM information_schema.tables", "does not declare"),
        ("SELECT * FROM sqlite_master", "does not declare"),
        ("SELECT * FROM nope", "'nope'"),
        ("SELECT * FROM memory.main.p", "'memory.main.p'"),
        ("SELECT (SELECT count(*) FROM nope) FROM ex", "'nope'"),
        ("INSERT INTO p SELECT * FROM p", "single SELECT"),
        ("CREATE TABLE z AS SELECT 1", "single SELECT"),
        ("COPY p TO '/tmp/x.csv'", "single SELECT"),
        ("ATTACH '/tmp/x.db'", "single SELECT"),
        ("SET threads = 4", "single SELECT"),
        ("PIVOT p ON u USING sum(amount)", "single SELECT"),
        ("SELECT 1; SELECT 2", "exactly one query"),
        ("SELECT 1; DROP TABLE p", "single SELECT"),
        ("SUMMARIZE p", "SUMMARIZE"),
        ("SELECT id FROM ex WHERE id = ?", "parameters"),
        ("", "empty"),
        ("  \n", "empty"),
        ("-- only a comment", "empty"),
        ("SELECT id,\n  v\nFROM FROM ex", "line 3: "),
        ("SELECT * FROM {{ ref('p') }}", "template"),
        ("SELECT nope FROM ex", "nope"),
    ],
)
def test_refused_queries(run: Check, query: str, message: str) -> None:
    with pytest.raises(LeakcheckError) as caught:
        run(query)
    assert message in str(caught.value)
    assert "src_" not in str(caught.value)


def test_engine_blocks_files_even_without_the_query_check(database: Build) -> None:
    with Sandbox(database(), make_config()) as sandbox:
        for sql in (
            "SELECT * FROM read_csv('/etc/hostname')",
            "SELECT * FROM read_csv('http://127.0.0.1:9/x.csv')",
            "SELECT * FROM sqlite_scan('/x', 't')",
            "ATTACH '/tmp/other.duckdb'",
            "COPY (SELECT 1) TO '/tmp/leak.csv'",
            "SET enable_external_access = true",
            "SET allow_unsigned_extensions = true",
            "SET threads = 4",
            f"INSERT INTO {sandbox.original('s')} VALUES (9, 'z')",
        ):
            with pytest.raises(duckdb.Error):
                sandbox.rows(sql)
        settings = dict(
            sandbox.rows(
                "SELECT name, value FROM duckdb_settings() WHERE name IN ('threads', "
                "'preserve_insertion_order', 'allow_unsigned_extensions', 'TimeZone')"
            )
        )
    assert settings == {
        "threads": "1",
        "preserve_insertion_order": "true",
        "allow_unsigned_extensions": "false",
        "TimeZone": "UTC",
    }


def test_python_variables_are_not_tables(database: Build) -> None:
    nope = [1]  # DuckDB can normally read Python variables by name
    with Sandbox(database(), make_config()) as sandbox, pytest.raises(duckdb.Error):
        sandbox.rows("SELECT * FROM nope")
    assert nope


def test_database_file_is_unchanged(database: Build) -> None:
    path = database()
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    verify(SAFE, path, make_config())
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert [entry.name for entry in path.parent.iterdir()] == [path.name]


def test_allowed_table_functions_and_shapes(run: Check) -> None:
    for query in (
        SAFE + ";  -- done",
        "-- first\n" + SAFE,
        "FROM ex SELECT id, 1 AS v",
        "WITH p AS (SELECT * FROM p) " + SAFE,
        "SELECT e.id, (SELECT count(*) FROM range(3)) AS v FROM ex e",
        "SELECT e.id, len(list(x.i ORDER BY x.i)) AS v FROM ex e, unnest([1, 2]) x(i) GROUP BY 1",
    ):
        assert not run(query).witnesses


def test_schema_qualified_and_case_insensitive_tables(database: Build) -> None:
    path = database(TABLES + 'CREATE SCHEMA raw; CREATE TABLE raw."Odd ""Name" AS FROM p;')
    config = make_config("  'raw.Odd \"Name': {available_time: SEEN, known_by: available_time}")
    query = 'SELECT e.id, count(q.u) AS v FROM MAIN.EX e LEFT JOIN Raw."odd ""name" q USING (u) GROUP BY 1'
    assert verify(query, path, config).verdict is VerifyVerdict.LEAK_EXPOSED


@pytest.mark.parametrize("content", [None, b"not a database at all" * 500, b""])
def test_bad_database(tmp_path: Path, content: bytes | None) -> None:
    path = tmp_path / "it's bad.duckdb"
    if content is not None:
        path.write_bytes(content)
    with pytest.raises(LeakcheckError):
        verify(SAFE, path, make_config())


def test_missing_table_and_column(run: Check) -> None:
    with pytest.raises(LeakcheckError, match="'zzz' is in the config but not in the database"):
        run(SAFE, "  zzz: {static: true}")
    with pytest.raises(
        LeakcheckError, match=r"'p' has no column 'nope'\. Its columns are: u, amount"
    ):
        run(SAFE, "  p: {event_time: nope, known_by: event_time}")


def test_table_name_with_a_dot(run: Check) -> None:
    tables = TABLES + 'CREATE TABLE "my.p" AS SELECT * FROM p;'
    query = 'SELECT e.id, sum(x.amount) v FROM ex e LEFT JOIN "my.p" x ON x.u = e.u GROUP BY 1'
    clock = "{available_time: seen, known_by: available_time}"
    assert run(query, f"  '\"my.p\"': {clock}", sql=tables).exit_code == 1
    with pytest.raises(LeakcheckError, match="If the dot is part of the table's name"):
        run(query, f"  my.p: {clock}", sql=tables)
