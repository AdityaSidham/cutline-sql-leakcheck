"""Positions in the user's SQL text.

sqlglot gives joins no position and reports the end of each token, so lines and columns are
computed from character offsets.
"""

from __future__ import annotations

from sqlglot import exp
from sqlglot.dialects.duckdb import DuckDB
from sqlglot.tokenizer_core import Token, TokenType

_JOIN_WORDS = frozenset({"INNER", "LEFT", "RIGHT", "FULL", "OUTER", "CROSS", "NATURAL", "ASOF",
                         "SEMI", "ANTI", "POSITIONAL"})  # fmt: skip


class SourceText:
    def __init__(self, sql: str) -> None:
        self._sql = sql
        self._tokens: list[Token] = DuckDB().tokenize(sql)

    def place(self, offset: int) -> tuple[int, int]:
        """1-based line and column of a character offset."""
        before = self._sql[:offset]
        return before.count("\n") + 1, offset - (before.rfind("\n") + 1) + 1

    def of_node(self, node: exp.Expr) -> tuple[int, int]:
        offset = first_offset(node)
        return self.place(offset) if offset is not None else (1, 1)

    def of_join(self, joined: exp.Expr) -> tuple[int, int]:
        """The start of the JOIN clause that brings in this table."""
        target = first_offset(joined)
        if target is None:
            return (1, 1)
        found = None
        for index, token in enumerate(self._tokens):
            if token.start >= target:
                break
            if token.token_type is TokenType.JOIN:
                found = index
        if found is None:
            return self.place(target)
        while found > 0 and self._tokens[found - 1].text.upper() in _JOIN_WORDS:
            found -= 1
        return self.place(self._tokens[found].start)


def first_offset(node: exp.Expr) -> int | None:
    starts = [part.meta["start"] for part in node.walk() if "start" in part.meta]
    return min(starts, default=None)
