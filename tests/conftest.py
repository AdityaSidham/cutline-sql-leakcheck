from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import duckdb
import pytest

from sql_leakcheck.config import Config, parse_config
from sql_leakcheck.models import VerifyResult
from sql_leakcheck.verify import DEFAULT_MAX_CUTOFFS, verify

T = "2024-01-02 09:00"
CONFIG = """\
version: 1
examples: {{table: ex, id: id, cutoff: cut}}
sources:
{sources}
"""
P = "  p: {event_time: made, available_time: seen, known_by: available_time%s}"
R = "  r: {available_time: seen, known_by: available_time}"
S = "  s: {static: true}"

# Example 1 has old and late rows, example 2 has only a late row, example 3 is a later example.
TABLES = f"""
CREATE TABLE ex AS SELECT * FROM (VALUES
  (1, 1, TIMESTAMP '{T}'), (2, 2, TIMESTAMP '{T}'), (3, 1, TIMESTAMP '2024-01-05 09:00')
) v(id, u, cut);
CREATE TABLE p AS SELECT * FROM (VALUES
  (1, 10.0::DOUBLE, TIMESTAMP '2023-12-29', TIMESTAMP '2023-12-29'),
  (1, 50.0, TIMESTAMP '2024-01-01 10:00', TIMESTAMP '2024-01-03 02:00'),
  (2, 70.0, TIMESTAMP '2024-01-04 12:00', TIMESTAMP '2024-01-04 13:00'),
  (1, 5.0, TIMESTAMP '2024-01-06', TIMESTAMP '2024-01-06')
) v(u, amount, made, seen);
CREATE TABLE r AS SELECT 1 AS u, 1 AS n, TIMESTAMP '2024-01-03 05:00' AS seen;
CREATE TABLE s AS SELECT * FROM (VALUES (1, 'a'), (2, 'b')) v(u, grp);
"""
JOIN = "SELECT e.id, {value} AS v FROM ex e LEFT JOIN p ON p.u = e.u {bound} GROUP BY e.id"
SAFE = JOIN.format(value="coalesce(sum(p.amount), 0)", bound="AND p.seen <= e.cut")


def make_config(*sources: str) -> Config:
    return parse_config(CONFIG.format(sources="\n".join(sources or (P % "", R, S))))


@pytest.fixture
def database(tmp_path: Path) -> Callable[[str], Path]:
    def build(sql: str = TABLES) -> Path:
        path = tmp_path / "test.duckdb"
        path.unlink(missing_ok=True)
        with duckdb.connect(str(path)) as connection:
            connection.execute(sql)
        return path

    return build


Check = Callable[..., VerifyResult]


@pytest.fixture
def run(database: Callable[[str], Path]) -> Check:
    def check(
        query: str,
        *sources: str,
        sql: str = TABLES,
        max_cutoffs: int | None = DEFAULT_MAX_CUTOFFS,
    ) -> VerifyResult:
        return verify(query, database(sql), make_config(*sources), max_cutoffs)

    return check


def seen(result: VerifyResult) -> set[tuple[str, str | None]]:
    """Which example and feature changed."""
    return {(w.difference.example[0], w.difference.feature) for w in result.witnesses}
