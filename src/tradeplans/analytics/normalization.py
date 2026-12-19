"""Observation-based transformations for ordered, single-instrument data."""

from numbers import Integral

import numpy as np
import pandas as pd


_FIELDS = ("open", "high", "low", "close")
_INTERVALS = {
    "between": ("close", "open", 1),
    "within": ("open", "close", 0),
    "open_to_open": ("open", "open", 1),
    "close_to_close": ("close", "close", 1),
}


def _numeric(series):
    if not pd.api.types.is_any_real_numeric_dtype(series.dtype):
        raise TypeError(f"{series.name} must contain real numbers")
    values = series.astype(float)
    if np.isinf(values).any():
        raise ValueError(f"{series.name} contains infinite values")
    return values


def returns(history: pd.DataFrame, *, mode=None, start=None, end=None, lag=None,
            method="log", terminal="missing") -> pd.DataFrame:
    """Compute returns indexed by the candle where the result becomes available.

    Choose a preset (default both) or specify start and end OHLC fields.
    lag=1 uses the previous candle's start field. lag=0 uses the same
    candle. The phase column distinguishes open and close on repeated labels.
    Optional open_time and close_time columns supply exact timestamps.
    """
    if not isinstance(history, pd.DataFrame):
        raise TypeError("history must be a DataFrame")
    if not history.columns.is_unique:
        raise ValueError("duplicate columns")
    for labels in (history.index, history.get("datetime")):
        if labels is not None and (not labels.is_unique or not labels.is_monotonic_increasing):
            raise ValueError("candles must be strictly increasing")
    if method not in ("log", "simple"):
        raise ValueError("method must be log or simple")

    if any(x is not None for x in (start, end, lag)):
        if mode is not None or start not in _FIELDS or end not in _FIELDS:
            raise ValueError("provide both OHLC fields without a preset mode")
        lag = 0 if lag is None else lag
        if isinstance(lag, bool) or not isinstance(lag, Integral) or lag not in (0, 1):
            raise ValueError("lag must be 0 or 1")
        intervals = [(f"{start}_to_{end}", start, end, lag)]
    else:
        if mode is None or mode == "both":
            modes = ["between", "within"]
        elif mode in _INTERVALS:
            modes = [mode]
        else:
            raise ValueError("unknown return mode")
        intervals = [(name, *_INTERVALS[name]) for name in modes]

    if terminal not in ("missing", "close") or (
        terminal == "close" and intervals[0][1:] != ("open", "open", 1)
    ):
        raise ValueError("terminal='close' requires open-to-open returns")

    times = {"open_time", "close_time"}.intersection(history.columns)
    if times:
        if len(times) != 2:
            raise ValueError("provide both open_time and close_time")
        opened, closed = history["open_time"], history["close_time"]
        if (opened.isna().any() or closed.isna().any() or not (opened < closed).all()
                or (closed.iloc[:-1].array > opened.iloc[1:].array).any()):
            raise ValueError("invalid or overlapping candle times")

    def component(data, name, source, target, offset):
        prices = {}
        for field in {source, target}:
            if field not in data:
                raise ValueError(f"missing price column {field}")
            prices[field] = _numeric(data[field])
            if (prices[field] <= 0).any():
                raise ValueError("observed prices must be positive")
        base = prices[source].shift(offset)
        ratio = prices[target] / base
        value = np.log(ratio) if method == "log" else ratio - 1
        phase = "open" if target == "open" and (offset or source == "open") else "close"
        result = pd.DataFrame({
            "return": value, "kind": name, "start": source, "end": target,
            "lag": offset, "phase": phase,
        }, index=data.index)
        if times:
            result["available_at"] = data[phase + "_time"]
        return result

    parts = [component(history, *interval) for interval in intervals]
    result = pd.concat(parts).sort_index(kind="stable") if len(parts) > 1 else parts[0]
    if terminal == "close" and len(history):
        last = component(history.tail(1), "terminal", "open", "close", 0)
        result = pd.concat([result, last])
    return result


def zscore(values: pd.Series, window: int, *, warmup: str = "nan") -> pd.Series:
    """Compare each value with the preceding window of observations in row order.

    During the first window, "nan" leaves scores missing, "expanding" uses
    at least two complete prior rows, and "backfill" fits the first full
    window to itself (retrospective only). Missing or constant reference
    windows yield NaN. Later windows always exclude the current value.
    Apply with groupby(...).transform for separate return distributions.
    """
    if not isinstance(values, pd.Series):
        raise TypeError("values must be a Series")
    if isinstance(window, bool) or not isinstance(window, Integral) or window < 2:
        raise ValueError("window must be an integer >= 2")
    if not values.index.is_monotonic_increasing:
        raise ValueError("observations must be ordered")
    values = _numeric(values)
    if warmup not in ("nan", "backfill", "expanding"):
        raise ValueError("warmup must be nan, backfill or expanding")
    prior = values.shift(1).rolling(window)
    scale = prior.std(ddof=1)
    scores = (values - prior.mean()) / scale.where((scale > 0) & (prior.max() > prior.min()))

    initial = values.iloc[:window]
    if warmup == "backfill" and len(initial) == window:
        # Never borrow a later fit across missing data or a flat first window.
        if initial.notna().all() and initial.max() > initial.min():
            scores.iloc[:window] = (initial - initial.mean()) / initial.std(ddof=1)
    elif warmup == "expanding":
        past = initial.expanding(min_periods=2)
        std = past.std(ddof=1)
        valid = initial.notna().cummin() & (past.max() > past.min()) & (std > 0)
        scores.iloc[:window] = (initial - past.mean().shift()) / std.where(valid).shift()
    return scores
