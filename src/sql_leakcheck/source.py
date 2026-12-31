"""Positions in the user's SQL text.

sqlglot gives joins no position and reports the end of each token, so lines and columns are
computed from character offsets.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from sqlglot import exp
from sqlglot.dialects.duckdb import DuckDB
from sqlglot.tokenizer_core import Token, TokenType

from .models import CheckVerdict, Waiver

_JOIN_WORDS = frozenset({"INNER", "LEFT", "RIGHT", "FULL", "OUTER", "CROSS", "NATURAL", "ASOF",
                         "SEMI", "ANTI", "POSITIONAL"})  # fmt: skip

_ADDRESSED = re.compile(r"\s*leakcheck(\s*:.*|\s*)", re.IGNORECASE)
_WAIVER = re.compile(r"^\s*leakcheck\s*:\s*ignore\s+(LEAK00[123])\b(.*)$", re.IGNORECASE)
_REASON = re.compile(r'^\s+reason="([^"]*)"\s*$')
_COMMENT = re.compile(r"--|/\*|\*/")


class SourceText:
    def __init__(self, sql: str) -> None:
        self._sql = sql
        self._tokens: list[Token] = DuckDB().tokenize(sql)

    def waivers(self) -> list[Waiver]:
        """Find real line comments in the gaps between SQL tokens."""
        found = []
        for offset, comment in self._line_comments():
            match = _WAIVER.fullmatch(comment)
            if match is None:
                if _ADDRESSED.fullmatch(comment):  # meant for us, so never ignore it in silence
                    found.append(Waiver(None, self.place(offset)[0], ""))
                continue
            rule, tail = match.groups()
            reason = _REASON.fullmatch(tail)
            found.append(
                Waiver(
                    CheckVerdict(rule.upper()),
                    self.place(offset)[0],
                    reason[1].strip() if reason else "",
                )
            )
        return found

    def _line_comments(self) -> Iterator[tuple[int, str]]:
        offset = 0
        for token in self._tokens:
            yield from _line_comments(self._sql[offset : token.start], offset)
            offset = token.end + 1
        yield from _line_comments(self._sql[offset:], offset)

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


def _line_comments(gap: str, offset: int) -> Iterator[tuple[int, str]]:
    depth = 0
    index = 0
    while match := _COMMENT.search(gap, index):
        index = match.end()
        if match[0] == "/*":
            depth += 1
        elif match[0] == "*/":
            depth -= 1
        elif depth == 0:
            newline = gap.find("\n", index)
            end = len(gap) if newline < 0 else newline
            yield offset + match.start(), gap[index:end].rstrip("\r")
            index = end


def first_offset(node: exp.Expr) -> int | None:
    starts = [part.meta["start"] for part in node.walk() if "start" in part.meta]
    return min(starts, default=None)
