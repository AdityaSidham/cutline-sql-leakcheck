"""Loading and validating ``leakcheck.yml``.

Every error names the line in the file, because a config that is silently misread would make
the tool test the wrong thing.
"""

from __future__ import annotations

import math
import re
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictStr,
    ValidationError,
    field_validator,
    model_validator,
)

from .models import LeakcheckError

CONFIG_NAMES = ("leakcheck.yml", "leakcheck.yaml", ".leakcheck.yml")

Location = tuple[str | int, ...]

_TABLE = re.compile(r'\s*(?:"((?:[^"]|"")+)"|([^".\s][^.]*?))\s*(\.|$)')


class KnownBy(StrEnum):
    AVAILABLE_TIME = "available_time"
    EVENT_TIME = "event_time"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _name(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be empty")
    return value


class TableName(BaseModel):
    """A one- or two-part table name. DuckDB names are case-insensitive, so keys are too.

    As in SQL, double quotes allow a dot inside a name: ``"daily.sales"``.
    """

    model_config = ConfigDict(frozen=True)
    schema_name: str
    table: str

    @classmethod
    def parse(cls, text: str) -> TableName:
        parts: list[str] = []
        place, more = 0, True
        while more:
            match = _TABLE.match(text, place)
            if match is None or len(parts) == 2:
                raise ValueError(f"'{text}' is not a table name; use 'table' or 'schema.table'")
            quoted, plain, end = match.groups()
            parts.append(quoted.replace('""', '"') if quoted else plain.strip())
            place, more = match.end(), end == "."
        return cls(schema_name=parts[0] if len(parts) == 2 else "main", table=parts[-1])

    @property
    def key(self) -> tuple[str, str]:
        return (self.schema_name.casefold(), self.table.casefold())


class Examples(_Strict):
    table: StrictStr
    id: tuple[StrictStr, ...] = Field(min_length=1)
    cutoff: StrictStr

    @field_validator("id", mode="before")
    @classmethod
    def _single_id(cls, value: object) -> object:
        return [value] if isinstance(value, str) else value

    @model_validator(mode="after")
    def _check(self) -> Examples:
        TableName.parse(self.table)
        for name in (*self.id, self.cutoff):
            _name(name)
        ids = [name.casefold() for name in self.id]
        if len(set(ids)) != len(ids):
            raise ValueError("id lists the same column twice")
        if self.cutoff.casefold() in ids:
            raise ValueError("cutoff cannot also be an id column")
        return self

    @property
    def name(self) -> TableName:
        return TableName.parse(self.table)


class Source(_Strict):
    event_time: StrictStr | None = None
    available_time: StrictStr | None = None
    known_by: KnownBy | None = None
    raise_column: StrictStr | None = None
    static: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def _check(self) -> Source:
        given = [
            key
            for key in ("event_time", "available_time", "known_by", "raise_column")
            if getattr(self, key) is not None
        ]
        if self.static:
            if given:
                raise ValueError(f"a static source cannot also set {', '.join(given)}")
            return self
        if self.known_by is None:
            raise ValueError(
                "known_by is required: set it to available_time or event_time, "
                "or set 'static: true' if the table never changes"
            )
        if getattr(self, self.known_by.value) is None:
            raise ValueError(
                f"known_by is {self.known_by.value}, but {self.known_by.value} is not set"
            )
        for key in given:
            _name(str(getattr(self, key)))
        times = {t.casefold() for t in (self.event_time, self.available_time) if t is not None}
        if self.raise_column is not None and self.raise_column.casefold() in times:
            raise ValueError("raise_column cannot be a time column")
        return self

    @property
    def clock(self) -> str:
        """The column that decides when a row became knowable."""
        column = self.available_time if self.known_by is KnownBy.AVAILABLE_TIME else self.event_time
        if column is None:  # pragma: no cover - ruled out by validation
            raise LeakcheckError("a static source has no clock")
        return column


class Tolerance(_Strict):
    absolute: float = 1e-9
    relative: float = 1e-9

    @property
    def widened(self) -> bool:
        """Whether the user chose to accept larger changes than the defaults do."""
        return self.absolute > 1e-9 or self.relative > 1e-9

    @field_validator("absolute", "relative")
    @classmethod
    def _sane(cls, value: float) -> float:
        if not math.isfinite(value) or value < 0:
            raise ValueError("must be a finite number that is zero or more")
        return value


class Config(_Strict):
    version: Literal[1]
    examples: Examples
    sources: dict[StrictStr, Source] = Field(min_length=1)
    tolerance: Tolerance = Tolerance()

    @field_validator("version", mode="before")
    @classmethod
    def _version(cls, value: object) -> object:
        if value is True:  # YAML 'yes' would otherwise equal 1
            raise ValueError("must be 1")
        return value

    @model_validator(mode="after")
    def _check(self) -> Config:
        seen = {self.examples.name.key: self.examples.table}
        ids = {name.casefold() for name in self.examples.id}
        for name, source in self.sources.items():
            key = TableName.parse(name).key
            if key in seen:
                raise ValueError(f"'{name}' and '{seen[key]}' are the same table")
            seen[key] = name
            if source.raise_column is not None and source.raise_column.casefold() in ids:
                raise ValueError(f"raise_column of '{name}' cannot be an example id column")
        return self

    @property
    def timed(self) -> dict[str, Source]:
        """Sources whose rows become knowable over time."""
        return {name: source for name, source in self.sources.items() if not source.static}


class _Loader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate keys instead of keeping the last one."""


def _mapping(loader: _Loader, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
    seen: set[str] = set()
    for key_node, _ in node.value:
        if not isinstance(key_node, yaml.ScalarNode):
            raise yaml.constructor.ConstructorError(
                None, None, "keys must be plain text", key_node.start_mark
            )
        if key_node.value in seen:
            raise yaml.constructor.ConstructorError(
                None, None, f"'{key_node.value}' appears twice", key_node.start_mark
            )
        seen.add(key_node.value)
    return dict(yaml.SafeLoader.construct_mapping(loader, node, deep=True))


_Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def _lines(root: yaml.Node | None) -> dict[Location, int]:
    """Map each position in the document to its 1-based line."""
    found: dict[Location, int] = {}
    stack: list[tuple[Location, yaml.Node]] = [((), root)] if root is not None else []
    visited: set[int] = set()
    while stack:
        where, node = stack.pop()
        found.setdefault(where, node.start_mark.line + 1)
        if id(node) in visited:
            continue
        visited.add(id(node))
        if isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                found[(*where, str(key.value))] = key.start_mark.line + 1
                stack.append(((*where, str(key.value)), value))
        elif isinstance(node, yaml.SequenceNode):
            stack.extend(((*where, index), item) for index, item in enumerate(node.value))
    return found


def read_text(path: Path, what: str) -> str:
    """Read UTF-8 text, dropping a byte-order mark, with readable errors."""
    try:
        return path.read_bytes().decode("utf-8-sig")
    except FileNotFoundError:
        raise LeakcheckError(f"{what} not found: {path}") from None
    except UnicodeDecodeError:
        raise LeakcheckError(f"{what} is not UTF-8 text: {path}") from None
    except OSError as error:
        raise LeakcheckError(f"cannot read {what} {path}: {error.strerror}") from None


def parse_config(text: str, name: str = "leakcheck.yml") -> Config:
    try:
        data = yaml.load(text, Loader=_Loader)
        lines = _lines(yaml.compose(text, Loader=_Loader))
    except yaml.MarkedYAMLError as error:
        mark = error.problem_mark or error.context_mark
        line = f":{mark.line + 1}" if mark else ""
        raise LeakcheckError(f"{name}{line}: invalid YAML: {error.problem}") from None
    except (yaml.YAMLError, ValueError, RecursionError) as error:
        raise LeakcheckError(f"{name}: invalid YAML: {error}") from None
    if not isinstance(data, dict):
        raise LeakcheckError(f"{name}: expected settings such as 'version: 1', but found none")
    try:
        return Config.model_validate(data)
    except ValidationError as error:
        raise LeakcheckError("\n".join(_explain(error, lines, name))) from None


def _explain(error: ValidationError, lines: dict[Location, int], name: str) -> list[str]:
    messages = []
    for item in error.errors(include_url=False, include_context=False):
        where: Location = tuple(item["loc"])
        known = where
        while known and known not in lines:
            known = known[:-1]
        text = {
            "extra_forbidden": "unknown setting",
            "missing": "this setting is required",
        }.get(item["type"], item["msg"].removeprefix("Value error, "))
        path = ".".join(str(part) for part in where)
        messages.append(f"{name}:{lines.get(known, 1)}: {path + ': ' if path else ''}{text}")
    return messages


def find_config(start: Path) -> Path:
    """Look for a config file next to the query, then in each parent folder."""
    folder = start.resolve()
    if not folder.is_dir():
        folder = folder.parent
    for candidate in (folder, *folder.parents):
        for name in CONFIG_NAMES:
            if (candidate / name).is_file():
                return candidate / name
    raise LeakcheckError(
        f"no {CONFIG_NAMES[0]} found in {folder} or any folder above it; pass one with --config"
    )


def load_config(path: Path) -> Config:
    return parse_config(read_text(path, "config file"), str(path))
