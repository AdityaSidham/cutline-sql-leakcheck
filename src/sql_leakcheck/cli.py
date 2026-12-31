"""Command line. Exit codes: 0 nothing found, 1 leak, 2 could not fully check."""

from __future__ import annotations

import argparse
import os
import sys
import traceback
from collections.abc import Sequence
from pathlib import Path

from . import __version__
from .config import Config, find_config, load_config, read_text
from .demo import run_demo
from .models import EXIT_NOT_CHECKED, EXIT_OK, CheckResult, FileCheck, LeakcheckError
from .report import (
    check_directory,
    check_json,
    check_text,
    error_json,
    verify_json,
    verify_text,
    versions,
)
from .static_rule import check
from .verify import DEFAULT_MAX_CUTOFFS, verify


def _max_cutoffs(value: str) -> int | None:
    if value.casefold() == "all":
        return None
    if not value.isascii() or not value.isdigit() or int(value) < 1:
        raise argparse.ArgumentTypeError("use a whole number of at least 1, or 'all'")
    return int(value)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sql-leakcheck",
        description="Catch training-data SQL that uses rows not knowable at prediction time.",
        epilog="Exit codes: 0 nothing found, 1 leak, 2 could not fully check.",
    )
    found = versions()
    shown = f"%(prog)s {__version__} (duckdb {found['duckdb']}, sqlglot {found['sqlglot']})"
    parser.add_argument("--version", action="version", version=shown)
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("query", type=Path, help="SQL file, or a directory for check")
    shared.add_argument("--config", type=Path, help="default: leakcheck.yml near the query")
    shared.add_argument("--format", choices=("text", "json"), default="text")

    commands.add_parser("check", parents=[shared], help="read the SQL only; no data needed")
    run = commands.add_parser(
        "verify", parents=[shared], help="run the SQL while hiding rows that arrived too late"
    )
    run.add_argument("--db", type=Path, required=True, help="DuckDB file, opened read-only")
    run.add_argument(
        "--max-cutoffs",
        type=_max_cutoffs,
        default=DEFAULT_MAX_CUTOFFS,
        metavar="N|all",
        help=f"test an even sample of at most N cutoffs (default: {DEFAULT_MAX_CUTOFFS})",
    )
    demo = commands.add_parser("demo", help="run five example queries through both checks")
    demo.add_argument("--dir", type=Path, help="keep the demo files in this new or empty folder")
    return parser


def _check_file(path: Path, config_path: Path | None) -> CheckResult:
    query = read_text(path, "query file")
    return check(query, load_config(config_path or find_config(path)))


def _run(arguments: argparse.Namespace) -> tuple[str, int]:
    name = str(arguments.query)
    as_json = arguments.format == "json"
    if arguments.command == "check":
        if arguments.query.is_dir():
            paths = sorted(
                path
                for path in arguments.query.rglob("*")
                if path.suffix.casefold() == ".sql" and path.is_file()
            )
            if not paths:
                raise LeakcheckError(f"no .sql files found in {arguments.query}")
            files = []
            for path in paths:
                try:
                    result: CheckResult | str = _check_file(path, arguments.config)
                except LeakcheckError as error:
                    result = str(error)
                except Exception as error:  # one file must not stop the rest
                    if str(error) == "Query interrupted":
                        raise
                    first = (str(error).strip() or type(error).__name__).splitlines()[0]
                    result = (
                        "internal error, so this file was not checked: "
                        f"{type(error).__name__}: {first}"
                    )
                files.append(FileCheck(str(path), result))
            return check_directory(files, name, as_json)
        checked = _check_file(arguments.query, arguments.config)
        return (check_json if as_json else check_text)(checked, name), checked.exit_code
    query = read_text(arguments.query, "query file")
    config: Config = load_config(arguments.config or find_config(arguments.query))
    tested = verify(query, arguments.db, config, arguments.max_cutoffs)
    output = verify_json(tested, config, name) if as_json else verify_text(tested, config)
    return output, tested.exit_code


def _show(output: str) -> None:
    print(output, flush=True)


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):  # never fail on a character the terminal lacks
            stream.reconfigure(errors="backslashreplace")
    arguments = argparse.Namespace()
    code = EXIT_NOT_CHECKED
    try:
        arguments = _parser().parse_args(argv)
        if arguments.command == "demo":
            return EXIT_OK if run_demo(arguments.dir, _show) else EXIT_NOT_CHECKED
        output, code = _run(arguments)
        _show(output)
        return code
    except BrokenPipeError:  # the reader, such as 'head', closed early
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return code
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    except LeakcheckError as error:
        message = str(error)
    except Exception as error:
        if isinstance(error, RuntimeError) and str(error) == "Query interrupted":
            print("interrupted", file=sys.stderr)  # DuckDB's own form of KeyboardInterrupt
            return 130
        # Python would exit with 1 here, which means "leak" to anyone reading the exit code.
        if os.environ.get("SQL_LEAKCHECK_DEBUG"):
            traceback.print_exc()
        first = (str(error).strip() or type(error).__name__).splitlines()[0]
        message = (
            f"internal error, so nothing was checked: {type(error).__name__}: {first}. "
            "Set SQL_LEAKCHECK_DEBUG=1 for details"
        )
    if getattr(arguments, "format", "text") == "json":
        _show(error_json(message))
    print(f"error: {message}", file=sys.stderr)
    return EXIT_NOT_CHECKED
