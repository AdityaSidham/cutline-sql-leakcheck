"""Recognize the physical window directions that can read future arrivals."""

from __future__ import annotations

from sqlglot import exp

_AGGREGATES = (exp.Sum, exp.Avg, exp.Max, exp.Min, exp.Count)


def covers_whole_partition(window: exp.Window) -> bool:
    """An aggregate window without ORDER BY or a frame reads every row of its partition."""
    return (
        isinstance(window.this, _AGGREGATES)
        and not window.this.find(exp.Order, exp.Filter, exp.Query)
        and not any(window.args.get(key) for key in ("alias", "order", "spec"))
    )


def window_reaches_future(window: exp.Window, *, descending: bool, event_time: bool) -> bool | None:
    if window.args.get("alias"):
        return None
    function = window.this
    if isinstance(function, exp.IgnoreNulls | exp.RespectNulls):
        function = function.this
    if isinstance(function, exp.Lag | exp.Lead):
        offset = function.args.get("offset")
        if offset is not None:
            if (
                not isinstance(offset, exp.Literal)
                or offset.is_string
                or not offset.name.isdecimal()
            ):
                return None
            if not offset.name.strip("0"):
                return False
        if isinstance(function.this, exp.Order) or window.args.get("spec"):
            return None
        return event_time or (isinstance(function, exp.Lag) == descending)
    if isinstance(function, exp.RowNumber | exp.Rank | exp.DenseRank):
        if function.args.get("expressions"):
            return None
        return event_time or descending
    if not isinstance(function, _AGGREGATES):
        return None
    if function.find(exp.Order, exp.Filter, exp.Query):
        return None

    spec = window.args.get("spec")
    if spec is None:  # DuckDB's ordered default is RANGE from unbounded preceding to current row.
        return event_time or descending
    if spec.args.get("exclude") or spec.args.get("kind") not in {"ROWS", "RANGE"}:
        return None
    start = _offset(spec.args.get("start"), spec.args.get("start_side"))
    end = _offset(spec.args.get("end"), spec.args.get("end_side"))
    if start is None or end is None:
        return None
    if event_time:
        return start != 0 or end != 0 or spec.args.get("kind") == "RANGE"
    return start < 0 if descending else end > 0


def _offset(bound: exp.Expr | str | None, side: str | None) -> int | None:
    if bound is None or bound == "CURRENT ROW":
        return 0
    if isinstance(bound, exp.Literal) and not bound.is_string and bound.name.isdecimal():
        if not bound.name.strip("0"):
            return 0
    elif bound != "UNBOUNDED":
        return None
    return {"PRECEDING": -1, "FOLLOWING": 1}.get(side or "")
