import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import CONFIG, JOIN, SAFE, TABLES, P, R, S
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

import sql_leakcheck.cli as cli
from sql_leakcheck.cli import main
from sql_leakcheck.config import Config
from sql_leakcheck.models import CheckResult

LEAKY = JOIN.format(value="coalesce(sum(p.amount), 0)", bound="")
# Alone, each source changes nothing: greatest() hides one behind the other.
BOTH = (
    "SELECT e.id, greatest((SELECT max(amount) FROM p WHERE p.u = e.u), "
    "(SELECT max(amount) FROM q WHERE q.u = e.u)) AS v FROM ex e"
)
SECOND = TABLES + "CREATE TABLE q AS SELECT * FROM p;"
Q = "  q: {available_time: seen, known_by: available_time}"


class Project:
    def __init__(self, folder: Path, database: Path, capsys: pytest.CaptureFixture[str]) -> None:
        self.folder, self.database, self._capsys = folder, database, capsys
        self.config()

    def config(self, *sources: str, text: str | None = None) -> None:
        lines = "\n".join(sources or (P % "", R, S))
        (self.folder / "leakcheck.yml").write_text(text or CONFIG.format(sources=lines))

    def run(self, command: str, query: str | bytes, *more: str) -> tuple[int, str, str]:
        path = self.folder / "query.sql"
        path.write_bytes(query if isinstance(query, bytes) else query.encode())
        extra = ["--db", str(self.database)] if command == "verify" and "--db" not in more else []
        code = main([command, str(path), *extra, *more])
        out, err = self._capsys.readouterr()
        assert "Traceback" not in out + err
        return code, out, err


@pytest.fixture
def project(
    tmp_path: Path, database: Callable[..., Path], capsys: pytest.CaptureFixture[str]
) -> Project:
    return Project(tmp_path, database(SECOND), capsys)


def test_leak_report(project: Project) -> None:
    code, out, err = project.run("verify", LEAKY)
    assert (code, err) == (1, "")
    assert out.startswith(
        "LEAK EXPOSED  v\n"
        "  example 1, cutoff 2024-01-02 09:00:00\n"
        "  baseline: 65.0    with later-known p rows removed: 10.0\n"
        "  source: p (reproduced alone), known by seen\n"
        "  affected: 3 of 3 tested examples (v: 3)\n"
        "  tested: 2 of 2 cutoffs x 1 change\n"
    )
    assert (
        "Value changes skipped: no raise_column configured, so leaks hidden by MAX() or MIN()"
        in out
    )
    assert "Floats match within 1e-09 absolute or 1e-09 relative." in out


def test_lowered_values_are_reported(project: Project, database: Callable[..., Path]) -> None:
    project.database = database("""
        CREATE TABLE ex AS SELECT 1 AS id, 1 AS u, TIMESTAMP '2024-01-02' AS cut;
        CREATE TABLE p AS SELECT * FROM (VALUES
          (1, 5, TIMESTAMP '2024-01-01', TIMESTAMP '2024-01-01'),
          (1, 10, TIMESTAMP '2024-01-03', TIMESTAMP '2024-01-03')
        ) v(u, amount, made, seen);
        """)
    project.config(P % ", raise_column: amount")
    query = JOIN.format(value="min(p.amount)", bound="")
    code, out, err = project.run("verify", query)
    assert (code, err) == (1, "")
    assert "with later-known p.amount values lowered below the minimum" in out

    code, out, err = project.run("verify", query, "--format", "json")
    assert (code, err) == (1, "")
    [witness] = json.loads(out)["witnesses"]
    assert (witness["change"], witness["lowered_column"], witness["raised_column"]) == (
        "lower",
        "amount",
        None,
    )


def test_check_waiver_output_and_verify_independence(project: Project) -> None:
    query = LEAKY.replace(
        "LEFT JOIN", '\n-- leakcheck: ignore LEAK001 reason="Frozen snapshot"\nLEFT JOIN'
    )
    code, out, err = project.run("check", query)
    assert (code, err) == (0, "")
    assert "WAIVED LEAK001" in out
    assert "Frozen snapshot" in out
    code, out, err = project.run("check", query, "--format", "json")
    assert (code, err) == (0, "")
    assert json.loads(out)["joins"][0]["waiver"]["reason"] == "Frozen snapshot"
    assert project.run("verify", query)[0] == 1


def test_directory_continues_after_an_error(
    project: Project, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = project.folder / "features"
    nested = folder / "extra"
    nested.mkdir(parents=True)
    (folder / "a_bad.sql").write_text("SELECT FROM WHERE")
    (folder / "b_clean.SQL").write_text(SAFE)
    (folder / "notes.txt").write_text("unrelated")
    leaking = nested / "c_leak.sql"
    leaking.write_text(LEAKY)

    assert main(["check", str(folder), "--format", "json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["summary"] == {
        "total": 3,
        "with_findings": 1,
        "not_fully_checked": 1,
        "without_findings": 1,
    }
    assert [item["exit_code"] for item in report["files"]] == [2, 0, 1]
    assert report["files"][0]["error"]

    leaking.unlink()
    assert main(["check", str(folder)]) == 2
    out = capsys.readouterr().out
    assert "2 files: 0 with findings, 1 not fully checked, 1 without findings" in out


def test_directory_survives_a_crash_in_one_file(
    project: Project, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = project.folder / "features"
    folder.mkdir()
    (folder / "a.sql").write_text("SELECT 'boom'")
    (folder / "b.sql").write_text(LEAKY)
    real = cli.check

    def crash(query: str, config: Config) -> CheckResult:
        if "boom" in query:
            raise ValueError("unexpected")
        return real(query, config)

    monkeypatch.setattr(cli, "check", crash)
    assert main(["check", str(folder)]) == 1
    out = capsys.readouterr().out
    assert "error: internal error, so this file was not checked: ValueError: unexpected" in out
    assert "2 files: 1 with findings, 1 not fully checked, 0 without findings" in out


def test_passing_report_never_says_safe(project: Project) -> None:
    code, out, _ = project.run("verify", SAFE)
    assert code == 0
    assert (
        "No leak exposed by 2 of 2 cutoffs x 1 change. Another cutoff or change could still expose one."
        in out
    )
    code, out, _ = project.run("verify", SAFE, "--max-cutoffs", "1")
    assert code == 0
    assert "No leak exposed by 1 of 2 cutoffs x 1 change." in out
    for command in ("check", "verify"):
        assert "safe" not in project.run(command, SAFE)[1].casefold()


def test_leaks_needing_every_source_are_not_blamed_on_one(project: Project) -> None:
    project.config(P % "", Q, R)  # r is unrelated to the query
    code, out, _ = project.run("verify", BOTH)
    assert code == 1
    assert "reproduced when removing all configured sources together: [p, q, r]" in out
    assert "This list may include unrelated sources." in out
    assert "reproduced alone" not in out


def test_every_source_that_leaks_alone_is_named(project: Project) -> None:
    project.config(P % "", Q)
    query = BOTH.replace("greatest(", "concat(")
    code, out, _ = project.run("verify", query)
    assert code == 1
    assert "source: p (reproduced alone)" in out
    assert "source: q (reproduced alone)" in out
    assert "together" not in out


@pytest.mark.parametrize(
    ("query", "message"),
    [
        (SAFE.replace("GROUP BY", "WHERE e.id > 1 GROUP BY"), "ROW COVERAGE ERROR"),
        ("SELECT e.id, 1 AS v FROM ex e JOIN p ON p.u = e.u", "INVALID COMPARISON"),
        (SAFE.replace("e.id,", "e.id, random() AS x,"), "INCONCLUSIVE"),
        ("SELECT id, 1 AS v FROM ex", "INCONCLUSIVE"),  # nothing to change
    ],
)
def test_each_unchecked_verdict_exits_2(project: Project, query: str, message: str) -> None:
    code, out, _ = project.run("verify", query)
    assert (code, out.splitlines()[0]) == (2, message)


def test_a_leak_wins_and_still_lists_what_was_not_checked(project: Project) -> None:
    project.config(P % ", raise_column: u", R, S)  # u is the join key
    code, out, _ = project.run("verify", LEAKY)
    assert code == 1
    assert "Not checked:\n  INCONCLUSIVE:" in out


def test_check_report(project: Project) -> None:
    code, out, _ = project.run("check", LEAKY)
    assert code == 1
    assert f"{project.folder / 'query.sql'}:1:" in out
    assert "LEAK001  p\n" in out
    assert "trace: p.seen -> p.seen" in out
    assert project.run("check", SAFE)[0] == 0
    code, out, _ = project.run("check", LEAKY.replace("p.u = e.u", "p.u = e.u OR p.u = 0"))
    assert code == 2
    assert "NOT ANALYZED is not a pass" in out
    code, out, _ = project.run("check", "SELECT id, 1 AS v FROM ex")
    assert (code, "nothing to check" in out) == (0, True)


def test_json(project: Project) -> None:
    code, out, _ = project.run("verify", LEAKY, "--format", "json")
    data = json.loads(out)
    assert (code, data["verdict"], data["schema_version"]) == (1, "LEAK EXPOSED", 1)
    assert data["coverage"]["cutoffs_tested"] == 2
    assert set(data["versions"]) == {"sql_leakcheck", "duckdb", "sqlglot"}
    code, out, err = project.run("verify", "SELEC", "--format", "json")
    assert (code, json.loads(out)["exit_code"]) == (2, 2)
    assert err.startswith("error: ")


@pytest.mark.parametrize("command", ["check", "verify"])
@pytest.mark.parametrize(
    "query",
    [
        "", " \n", "-- only a comment", "SELECT", "SELECT 1; SELECT 2", "SELECT (((", "SELECT 'abc", 'SELECT "abc',
        "SELECT {{ ref('p') }} FROM ex", "{% if x %} SELECT 1 {% endif %}", "SELECT $1 FROM ex", "SELECT ? FROM ex",
        "DROP TABLE p", "INSERT INTO p SELECT * FROM p", "COPY p TO 'x.csv'", "ATTACH 'x.db'", "PRAGMA version",
        "SET threads = 4", "INSTALL httpfs", "SELECT * FROM missing", "SELECT * FROM 'file.csv'",
        "SELECT * FROM read_csv('/etc/passwd')", "SELECT * FROM duckdb_databases()", "SELECT * FROM query('SELECT 1')",
        "SELECT * FROM other.main.p", "WITH RECURSIVE", "SELECT \x00", b"\xff\xfe\x00SELECT", "SELECT " + "(" * 3000,
        "SELECT " + "(" * 400 + "1" + ")" * 400 + " AS v FROM ex", "SELECT " + "NOT " * 5000 + "true AS v FROM ex",
    ],
)  # fmt: skip
def test_bad_queries_exit_2(project: Project, command: str, query: str | bytes) -> None:
    code, out, err = project.run(command, query)
    assert code == 2
    assert out + err
    assert "internal error" not in err


@pytest.mark.parametrize(
    "text",
    ["", "[]", "version: 1", ": : :", "\t- a", "version: 2", "a: &a [*a]", "- 1\n- 2", "version: 1\nexamples: 3",
     CONFIG.format(sources="  p: {}"), CONFIG.format(sources=P % "") + "typo: 1\n"],
)  # fmt: skip
def test_bad_config_exits_2(project: Project, text: str) -> None:
    (project.folder / "leakcheck.yml").write_text(text)
    for command in ("check", "verify"):
        code, _, err = project.run(command, SAFE)
        assert code == 2
        assert err.startswith("error: ")
        assert "internal error" not in err


def test_missing_files_exit_2(project: Project, capsys: pytest.CaptureFixture[str]) -> None:
    empty = project.folder / "empty"
    empty.mkdir()
    for arguments in (
        ["check", str(project.folder / "nope.sql")],
        ["check", str(empty)],
        ["check", str(project.folder / "query.sql"), "--config", str(project.folder / "nope.yml")],
        ["verify", str(project.folder / "query.sql"), "--db", str(project.folder / "nope.db")],
        ["verify", str(project.folder / "query.sql"), "--db", str(project.folder)],
    ):
        (project.folder / "query.sql").write_text(SAFE)
        assert main(arguments) == 2
        assert "Traceback" not in capsys.readouterr().err
    assert not (project.folder / "nope.db").exists()


@pytest.mark.parametrize("limit", ["0", "-1", "1.5", "many", "", "²"])
def test_bad_limit_is_a_usage_error(project: Project, limit: str) -> None:
    with pytest.raises(SystemExit) as stop:
        project.run("verify", SAFE, f"--max-cutoffs={limit}")
    assert stop.value.code == 2


def test_all_cutoffs(project: Project) -> None:
    assert project.run("verify", SAFE, "--max-cutoffs", "all")[0] == 0


def test_a_crash_never_looks_like_a_leak(
    project: Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def crash(*_: object) -> None:
        raise ZeroDivisionError

    monkeypatch.setattr(cli, "check", crash)
    code, _, err = project.run("check", SAFE)
    assert code == 2
    assert "internal error, so nothing was checked: ZeroDivisionError" in err
    monkeypatch.setenv("SQL_LEAKCHECK_DEBUG", "1")
    assert main(["check", str(project.folder / "query.sql")]) == 2
    assert "Traceback" in capsys.readouterr().err


def test_every_leaking_source_is_reported(project: Project) -> None:
    project.config(P % "", Q, R)
    two = "SELECT e.id, (SELECT sum(amount) FROM p WHERE p.u = e.u) a, (SELECT count(*) FROM r WHERE r.u = e.u) b FROM ex e"
    out = project.run("verify", two)[1]
    assert "source: p (reproduced alone), known by seen" in out
    assert "also leaks: r (reproduced alone), known by seen (b: 1)" in out
    both = BOTH.replace(
        "SELECT e.id,", "SELECT e.id, (SELECT count(*) FROM r WHERE r.u = e.u) AS a,"
    )
    out = project.run("verify", both)[1]
    assert "source: r (reproduced alone)" in out
    assert "also leaks only when removing all configured sources together (v: " in out


def test_json_stays_small(
    tmp_path: Path, database: Callable[..., Path], capsys: pytest.CaptureFixture[str]
) -> None:
    tables = """
    CREATE TABLE ex AS SELECT i AS id, i AS u, TIMESTAMP '2024-01-01' AS cut FROM range(5000) t(i);
    CREATE TABLE p AS SELECT i AS u, 5.0 AS amount, TIMESTAMP '2024-01-02' AS made, TIMESTAMP '2024-01-02' AS seen FROM range(5000) t(i);
    """
    project = Project(tmp_path, database(tables), capsys)
    project.config(P % "")
    query = "SELECT e.id, sum(p.amount) a, max(p.amount) b FROM ex e LEFT JOIN p ON p.u = e.u GROUP BY 1"
    data = json.loads(project.run("verify", query, "--format", "json")[1])
    assert (len(data["witnesses"]), data["witnesses_total"]) == (100, 10000)
    assert {w["feature"] for w in data["witnesses"]} == {"a", "b"}
    assert data["affected_examples"] == {"a": 5000, "b": 5000}


@pytest.mark.parametrize("message", ["Query interrupted", None])
def test_ctrl_c_is_not_an_internal_error(
    project: Project, monkeypatch: pytest.MonkeyPatch, message: str | None
) -> None:
    def interrupt(*_: object) -> None:
        raise RuntimeError(message) if message else KeyboardInterrupt

    monkeypatch.setattr(cli, "verify", interrupt)
    assert project.run("verify", SAFE) == (130, "", "interrupted\n")


def test_control_characters_in_values_are_escaped(project: Project) -> None:
    query = LEAKY.replace(
        "coalesce(sum(p.amount), 0)", "chr(27) || '[31m' || chr(10) || sum(p.amount)"
    )
    out = project.run("verify", query)[1]
    assert "\x1b" not in out
    assert "\\x1b[31m\\n65.0" in out


def test_as_a_real_process(project: Project) -> None:
    (project.folder / "query.sql").write_text(LEAKY)
    base = [sys.executable, "-m", "sql_leakcheck"]
    query = ["verify", "query.sql", "--db", str(project.database)]
    environment = {**os.environ, "PYTHONIOENCODING": "ascii"}

    def start(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            base + arguments,
            cwd=project.folder,
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
        )

    assert start(query).returncode == 1
    assert start([]).returncode == 2
    assert "duckdb" in start(["--version"]).stdout
    (project.folder / "query.sql").write_text(LEAKY.replace("AS v", 'AS "é😀"'), encoding="utf-8")
    result = start(query)
    assert (result.returncode, result.stderr) == (1, "")


def test_closed_pipe_keeps_the_exit_code(project: Project) -> None:
    (project.folder / "query.sql").write_text(LEAKY)
    read, write = os.pipe()
    os.close(read)
    command = [sys.executable, "-m", "sql_leakcheck", "check", "query.sql"]
    result = subprocess.run(
        command, cwd=project.folder, stdout=write, stderr=subprocess.PIPE, text=True, timeout=60
    )
    os.close(write)
    assert (result.returncode, result.stderr) == (1, "")


# Fuzzing: whatever comes in, the exit code is 0, 1 or 2 and there is never an internal error.

WORDS = st.sampled_from(
    [*SAFE.replace("(", " ( ").replace(")", " ) ").split(), *LEAKY.split(), "p.seen <= e.cut", "OR", "NOT", "WITH q AS (",
     "UNION", "OVER ()", "*", "COLUMNS(*)", "s", "r", "ex", "LATERAL", "USING (u)", ",", ";", "'", '"', "--", "/*", "$$",
     "NULL", "::DATE", "INTERVAL 1 DAY", "QUALIFY", "PIVOT", "TABLESAMPLE 5%", "[1, 2]", "{'a': 1}", "x -> x", "é", "😀"]
)  # fmt: skip


@st.composite
def mutated(draw: st.DrawFn) -> str:
    words = draw(st.sampled_from([SAFE, LEAKY, BOTH])).split(" ")
    for _ in range(draw(st.integers(1, 4))):
        place = draw(st.integers(0, len(words) - 1))
        action = draw(st.sampled_from(["drop", "insert", "replace", "swap"]))
        if action == "insert":
            words.insert(place, draw(WORDS))
        elif action == "replace":
            words[place] = draw(WORDS)
        elif action == "swap":
            words[place], words[0] = words[0], words[place]
        elif len(words) > 1:
            del words[place]
    return " ".join(words)


QUERIES = st.one_of(
    mutated(), mutated(), st.lists(WORDS, max_size=12).map(" ".join), st.text(max_size=60)
)
SETTINGS = settings(
    max_examples=150, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)


@pytest.mark.parametrize("command", ["check", "verify"])
@SETTINGS
@given(query=QUERIES)
def test_any_query_gives_a_clean_exit(project: Project, command: str, query: str) -> None:
    code, _, err = project.run(command, query.encode("utf-8", "replace"))
    assert code in {0, 1, 2}
    assert "internal error" not in err


@SETTINGS
@given(data=st.data())
def test_any_config_gives_a_clean_exit(project: Project, data: st.DataObject) -> None:
    text = CONFIG.format(sources="\n".join([P % ", raise_column: amount", R, S]))
    for _ in range(data.draw(st.integers(1, 4))):
        start = data.draw(st.integers(0, len(text)))
        end = data.draw(st.integers(start, min(len(text), start + 8)))
        text = (
            text[:start]
            + data.draw(
                st.sampled_from(
                    [
                        "",
                        " ",
                        "\n",
                        ":",
                        "{",
                        "]",
                        "null",
                        "[1]",
                        "&a",
                        "*a",
                        "!!x",
                        "é",
                        "0x1",
                        "-",
                    ]
                )
            )
            + text[end:]
        )
    (project.folder / "leakcheck.yml").write_bytes(text.encode())
    code, _, err = project.run("check", SAFE)
    assert code in {0, 1, 2}
    assert "internal error" not in err
