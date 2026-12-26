"""The demo: five small queries, each run through the static rule and the verifier."""

from __future__ import annotations

import os
import shlex
import tempfile
from collections.abc import Callable
from importlib.resources import files
from pathlib import Path

import duckdb

from ..config import load_config, read_text
from ..models import CheckVerdict, LeakcheckError, VerifyVerdict
from ..report import check_text, verify_text
from ..static_rule import check
from ..verify import verify

DATABASE = "demo.duckdb"

EXPECTED = {
    "01_missing_bound": (CheckVerdict.LEAK001, VerifyVerdict.LEAK_EXPOSED),
    "02_late_arrival": (CheckVerdict.LEAK001, VerifyVerdict.LEAK_EXPOSED),
    "03_correct": (CheckVerdict.NO_FINDING, VerifyVerdict.NO_LEAK_EXPOSED),
    "04_drops_no_history": (CheckVerdict.NO_FINDING, VerifyVerdict.ROW_COVERAGE_ERROR),
    "05_membership": (CheckVerdict.NOT_ANALYZED, VerifyVerdict.LEAK_EXPOSED),
}


def write_demo(folder: Path) -> None:
    """Copy the demo files into an empty folder and build the database."""
    try:
        _write(folder)
    except (OSError, duckdb.Error) as error:
        why = error.strerror if isinstance(error, OSError) and error.strerror else error
        raise LeakcheckError(f"cannot write the demo to {folder}: {why}") from None


def _write(folder: Path) -> None:
    if folder.exists() and (not folder.is_dir() or any(folder.iterdir())):
        raise LeakcheckError(f"{folder} already exists and is not an empty folder")
    source = files("sql_leakcheck") / "demo"
    (folder / "queries").mkdir(parents=True)
    for name in ("leakcheck.yml", "setup.sql", *(f"queries/{name}.sql" for name in EXPECTED)):
        text = source.joinpath(*name.split("/")).read_text(encoding="utf-8")
        (folder / name).write_text(text, encoding="utf-8")
    with duckdb.connect(str(folder / DATABASE)) as connection:
        connection.execute((folder / "setup.sql").read_text(encoding="utf-8"))


def run_demo(folder: Path | None, show: Callable[[str], None]) -> bool:
    """Run every query and return whether all results are the expected ones."""
    if folder is None:
        with tempfile.TemporaryDirectory(prefix="sql-leakcheck-") as temporary:
            return _run(Path(temporary) / "demo", show)
    matched = _run(folder, show)
    show(f"\nFiles are in {folder}. Try:")
    query, database = folder / "queries" / "02_late_arrival.sql", folder / DATABASE
    start = "uv run " if "UV_RUN_RECURSION_DEPTH" in os.environ else ""
    show(
        f"  {start}sql-leakcheck verify {shlex.quote(str(query))} --db {shlex.quote(str(database))}"
    )
    return matched


def _run(folder: Path, show: Callable[[str], None]) -> bool:
    write_demo(folder)
    show(
        "Customer 1 bought something on Monday. The row reached the warehouse on Wednesday.\n"
        "Customer 2 had no history yet. Both predictions were made on Tuesday."
    )
    config = load_config(folder / "leakcheck.yml")
    matched = True
    for name, expected in EXPECTED.items():
        path = folder / "queries" / f"{name}.sql"
        query = read_text(path, "query file")
        static, tested = check(query, config), verify(query, folder / DATABASE, config)
        show(f"\n=== {name}.sql")
        show("\n".join(line for line in query.splitlines() if line.startswith("--")))
        show("\n[check]  " + _brief(check_text(static, f"{name}.sql")))
        show("[verify] " + _brief(verify_text(tested, config)))
        matched &= ([join.verdict for join in static.joins], tested.verdict) == (
            [expected[0]],
            expected[1],
        )
    if matched:
        show(f"\nAll {len(EXPECTED)} queries gave the expected results.")
    else:
        show("\nSome results are not the expected ones.")
    return matched


def _brief(report: str) -> str:
    """The report without its closing notes, indented under its label."""
    lines = report.split("\nNotes:")[0].split("\nNOT ANALYZED is not a pass")[0].splitlines()
    return "\n         ".join(lines)
