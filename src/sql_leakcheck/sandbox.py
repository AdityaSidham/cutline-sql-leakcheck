"""An isolated DuckDB session in which later-known rows can be altered.

The user's database is attached read-only under a random name. The query sees only views with
the declared table names, so changing a view changes what the query can read.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType

import duckdb

from .config import Config, TableName
from .models import LeakcheckError

_CONNECT: dict[str, str | bool | int | float | list[str]] = {
    "allow_unsigned_extensions": "false",
    "allow_community_extensions": "false",
    "autoinstall_known_extensions": "false",
    "autoload_known_extensions": "false",
    # Even two identical runs can differ with several threads, so every run uses one.
    "threads": "1",
    "preserve_insertion_order": "true",
}


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def text(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def reason(error: BaseException) -> str:
    """The useful first line of a DuckDB error."""
    return (str(error).strip() or type(error).__name__).splitlines()[0]


@dataclass(frozen=True)
class Column:
    name: str
    type: str


class Sandbox:
    def __init__(self, database: Path, config: Config) -> None:
        if not database.is_file():
            raise LeakcheckError(f"database not found: {database}")
        self.config = config
        self._source = f"src_{secrets.token_hex(8)}"
        self._work = f"work_{secrets.token_hex(8)}"
        self._connection = duckdb.connect(config=_CONNECT)
        try:
            self._open(database)
        except duckdb.Error as error:
            self._connection.close()
            raise LeakcheckError(f"cannot open {database}: {reason(error)}") from None
        try:
            self.columns = {
                name: self._table_columns(name) for name in (config.examples.table, *config.sources)
            }
            for name in self.columns:
                self.set_view(name)
        except BaseException:
            self._connection.close()
            raise

    def _open(self, database: Path) -> None:
        run = self._connection.execute
        run("SET TimeZone = 'UTC'")
        run("SET python_enable_replacements = false")
        path = text(str(database.resolve()))
        run(f"ATTACH {path} AS {self._source} (TYPE duckdb, READ_ONLY)")
        # This also blocks ATTACH, so it has to come after it. Neither setting can be undone.
        run("SET enable_external_access = false")
        run("SET lock_configuration = true")

    def __enter__(self) -> Sandbox:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self._connection.close()

    @property
    def connection(self) -> duckdb.DuckDBPyConnection:
        return self._connection

    def rows(self, sql: str) -> list[tuple[object, ...]]:
        return self._connection.execute(sql).fetchall()

    def scalar(self, sql: str) -> object:
        return self.rows(sql)[0][0]

    def count(self, sql: str) -> int:
        return int(str(self.scalar(sql)))

    def original(self, name: str) -> str:
        """The untouched table inside the attached database."""
        table = TableName.parse(name)
        return f"{self._source}.{quote(table.schema_name)}.{quote(table.table)}"

    def _table_columns(self, name: str) -> dict[str, Column]:
        try:
            rows = self.rows(f"DESCRIBE SELECT * FROM {self.original(name)}")
        except duckdb.Error:
            hint = ""
            if "." in name and '"' not in name:
                hint = f". If the dot is part of the table's name, write '\"{name}\"'"
            raise LeakcheckError(
                f"table '{name}' is in the config but not in the database{hint}"
            ) from None
        return {str(row[0]).casefold(): Column(str(row[0]), str(row[1])) for row in rows}

    def column(self, table: str, name: str) -> Column:
        found = self.columns[table].get(name.casefold())
        if found is None:
            known = ", ".join(column.name for column in self.columns[table].values())
            raise LeakcheckError(f"'{table}' has no column '{name}'. Its columns are: {known}")
        return found

    def set_view(self, name: str, select: str = "*", tail: str = "") -> None:
        table = TableName.parse(name)
        schema = quote(table.schema_name)
        self._connection.execute(f"CREATE SCHEMA IF NOT EXISTS memory.{schema}")
        self._connection.execute(
            f"CREATE OR REPLACE VIEW memory.{schema}.{quote(table.table)} AS "
            f"SELECT {select} FROM {self.original(name)} {tail}"
        )

    def temp(self, label: str) -> str:
        """The name of an internal table that a query cannot guess."""
        return f"{self._work}_{label}"

    def make(self, label: str, sql: str) -> str:
        """Store a result exactly as DuckDB computed it, so no value passes through Python."""
        name = self.temp(label)
        self._connection.execute(f"CREATE OR REPLACE TEMP TABLE {name} AS\n{sql}")
        return name

    def describe(self, query: str) -> list[Column]:
        return [Column(str(row[0]), str(row[1])) for row in self.rows(f"DESCRIBE\n{query}")]
