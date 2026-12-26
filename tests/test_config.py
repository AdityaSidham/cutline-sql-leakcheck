from pathlib import Path

import pytest

from sql_leakcheck.config import TableName, find_config, load_config, parse_config
from sql_leakcheck.models import LeakcheckError

GOOD = """\
version: 1
examples:
  table: training_examples
  id: [example_id]
  cutoff: predicted_at
sources:
  purchases:
    event_time: purchased_at
    available_time: ingested_at
    known_by: available_time
    raise_column: amount
  country_codes:
    static: true
"""


def test_good_config() -> None:
    config = parse_config(GOOD)
    assert config.examples.id == ("example_id",)
    assert config.sources["purchases"].clock == "ingested_at"
    assert list(config.timed) == ["purchases"]
    assert config.tolerance.absolute == config.tolerance.relative == 1e-9


def test_event_time_clock_and_single_id() -> None:
    text = GOOD.replace("known_by: available_time", "known_by: event_time")
    config = parse_config(text.replace("[example_id]", "example_id"))
    assert config.sources["purchases"].clock == "purchased_at"
    assert config.examples.id == ("example_id",)


@pytest.mark.parametrize(
    ("old", "new", "line", "message"),
    [
        ("version: 1", "version: 2", 1, "version"),
        ("version: 1", "version: yes", 1, "must be 1"),
        ("version: 1\n", "", 1, "version: this setting is required"),
        ("  cutoff: predicted_at\n", "", 2, "examples.cutoff: this setting is required"),
        ("  cutoff: predicted_at", "  cutof: predicted_at", 5, "unknown setting"),
        ("  cutoff: predicted_at", "  cutoff: example_id", 2, "cannot also be an id"),
        ("id: [example_id]", "id: []", 4, "examples.id"),
        ("id: [example_id]", "id: [a, A]", 2, "same column twice"),
        ("id: [example_id]", "id: ['']", 2, "must not be empty"),
        ("    known_by: available_time\n", "", 7, "known_by is required"),
        ("known_by: available_time", "known_by: whenever", 10, "available_time"),
        ("    available_time: ingested_at\n", "", 7, "available_time is not set"),
        ("raise_column: amount", "raise_column: INGESTED_AT", 7, "cannot be a time column"),
        ("raise_column: amount", "raise_column: example_id", 1, "cannot be an example id"),
        ("static: true", "static: true\n    known_by: event_time", 12, "static source cannot"),
        ("static: true", "static: 'true'", 13, "static"),
        ("country_codes:", "Main.Purchases:", 1, "same table"),
        ("country_codes:", "a.b.c:", 1, "not a table name"),
        ("country_codes:", "purchases:", 12, "'purchases' appears twice"),
        ("version: 1", "version: 1\ntolerance: {absolute: -1}", 2, "zero or more"),
        ("version: 1", "version: 1\ntolerance: {relative: .nan}", 2, "finite"),
        ("version: 1", "version: 1\nstrict: true", 2, "strict: unknown setting"),
        ("version: 1", "version: 1\n  bad: x", 2, "invalid YAML"),
        ("version: 1", "version: 1\n? [a]\n: 1", 2, "plain text"),
        ("version: 1", "version: 1\nx: !!python/object:os.x {}", 2, "invalid YAML"),
    ],
)
def test_errors_name_the_line(old: str, new: str, line: int, message: str) -> None:
    assert old in GOOD
    with pytest.raises(LeakcheckError) as caught:
        parse_config(GOOD.replace(old, new, 1), "c.yml")
    assert message in str(caught.value)
    assert f"c.yml:{line}:" in str(caught.value)


@pytest.mark.parametrize("text", ["", "# only a comment", "- a\n- b", "just text", "\x00"])
def test_not_a_mapping(text: str) -> None:
    with pytest.raises(LeakcheckError, match=r"YAML|expected settings"):
        parse_config(text)


def test_recursive_yaml_is_an_error() -> None:
    with pytest.raises(LeakcheckError):
        parse_config("version: 1\nexamples: &a\n  table: *a\n")


def test_find_config_walks_up(tmp_path: Path) -> None:
    (tmp_path / "leakcheck.yml").write_text(GOOD)
    query = tmp_path / "a" / "b" / "q.sql"
    query.parent.mkdir(parents=True)
    query.touch()
    assert find_config(query) == (tmp_path / "leakcheck.yml").resolve()


def test_file_errors(tmp_path: Path) -> None:
    with pytest.raises(LeakcheckError, match="not found"):
        load_config(tmp_path / "missing.yml")
    (tmp_path / "latin.yml").write_bytes(b"version: \xff")
    with pytest.raises(LeakcheckError, match="not UTF-8"):
        load_config(tmp_path / "latin.yml")
    with pytest.raises(LeakcheckError, match="cannot read"):
        load_config(tmp_path)
    (tmp_path / "bom.yml").write_bytes(b"\xef\xbb\xbf" + GOOD.encode())
    assert load_config(tmp_path / "bom.yml") == parse_config(GOOD)


def test_table_names_with_dots_are_quoted() -> None:
    assert TableName.parse('"daily.sales"').key == ("main", "daily.sales")
    assert TableName.parse(' raw . "a ""b"".c" ').key == ("raw", 'a "b".c')
    assert TableName.parse('raw.Odd "Name').key == ("raw", 'odd "name')
    for bad in ('"open', '"a"b', "a.", ".a", "a..b", '""', '"a"."b"."c"', " "):
        with pytest.raises(ValueError, match="not a table name"):
            TableName.parse(bad)
