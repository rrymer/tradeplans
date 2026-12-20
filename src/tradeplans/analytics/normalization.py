"""Observation-based transformations for ordered, single-instrument data."""

from functools import lru_cache
from math import exp, lgamma, sqrt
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


def _centered_zscore(values: pd.Series, window: int, warmup: str) -> pd.Series:
    """Include the current row and apply the edge policy at both ends."""
    clipped = warmup == "expanding"
    reference = values.rolling(window, center=True, min_periods=2 if clipped else window)
    mean = reference.mean()
    scale = reference.std(ddof=1)
    valid = (scale > 0) & (reference.max() > reference.min())
    if clipped:
        # Only the series boundaries may shorten a window. Never skip missing rows.
        missing = values.isna().rolling(window, center=True, min_periods=1).max()
        valid &= missing.eq(0)
    scale = scale.where(valid)

    if warmup == "backfill" and len(values) >= window:
        # Clamp reference positions, preserving invalid fits and duplicate labels.
        left = window // 2
        last = len(values) - window + left
        positions = np.arange(len(values)).clip(left, last)
        mean = mean.take(positions).set_axis(values.index)
        scale = scale.take(positions).set_axis(values.index)
    return (values - mean) / scale


@lru_cache(maxsize=4096)
def _c4(n: int) -> float:
    """Expected sample SD divided by population SD for independent normal draws."""
    return sqrt(2 / (n - 1)) * exp(lgamma(n / 2) - lgamma((n - 1) / 2))


def _leave_out(values, start, stop, positions):
    """Score selected positions without including them in their own moments."""
    x = values.to_numpy()
    out = np.full(len(positions), np.nan)
    if not len(positions):
        return out
    # Bound temporary matrices. Direct centering avoids catastrophic
    # cancellation when the omitted observation dominates the variance.
    width = int((stop - start).max())
    offsets = np.arange(width)
    batch = max(1, 500_000 // width)
    for first in range(0, len(positions), batch):
        rows = positions[first:first + batch]
        idx = start[rows, None] + offsets
        keep = (idx < stop[rows, None]) & (idx != rows[:, None])
        ref = x[np.minimum(idx, len(x) - 1)]
        mean = np.mean(ref, axis=1, where=keep)
        sd = np.std(ref, axis=1, where=keep, ddof=1)
        valid = (sd > 0) & (np.min(ref, axis=1, where=keep, initial=np.inf)
                            < np.max(ref, axis=1, where=keep, initial=-np.inf))
        np.divide(x[rows] - mean, sd, where=valid, out=out[first:first + len(rows)])
    return out


def _adjust_scores(values, scores, window, center, warmup, exclude_current, correction):
    """Recover the exact positional bounds of each reference window."""
    i = np.arange(len(values))
    start = i - (window // 2 if center else window)
    if warmup == "backfill" and len(values) >= window:
        start = start.clip(0, len(values) - window)
    stop = (start + window).clip(max=len(values))
    start = start.clip(min=0)
    n = stop - start
    if exclude_current:
        omitted = (start <= i) & (i < stop)
        if warmup != "expanding":
            omitted &= n == window
        n = n - omitted
        scores.iloc[omitted] = np.nan
        positions = i[omitted & (n >= 2)]
        scores.iloc[positions] = _leave_out(values, start, stop, positions)
    if correction == "c4":
        sizes, inverse = np.unique(n, return_inverse=True)
        factors = np.array([_c4(int(k)) if k >= 2 else np.nan for k in sizes])
        scores = scores * factors[inverse]
    return scores


def zscore(values: pd.Series, window: int, *, warmup: str = "nan",
           center: bool = False, exclude_current: bool = False,
           correction: str = "sample") -> pd.Series:
    """Score rows against a prior (default) or centered sample window.

    With center=True the window includes the scored row, window // 2
    preceding rows and the remaining following rows. This is retrospective.
    At either boundary, "nan" requires full windows, "expanding" clips
    to available rows, and "backfill" uses the nearest full window's fit.

    With center=False, "expanding" uses available prior rows during
    warm-up and "backfill" fits the first full window to itself.
    exclude_current removes the target after selecting the reference bounds.
    correction="c4" divides sample SD by its Gaussian finite-sample factor.
    All fits require at least two complete observations and positive
    sample variance. Use groupby(...).transform for separate series.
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
    if not isinstance(center, bool):
        raise TypeError("center must be a boolean")
    if not isinstance(exclude_current, bool):
        raise TypeError("exclude_current must be a boolean")
    if correction not in ("sample", "c4"):
        raise ValueError("correction must be sample or c4")
    if center and exclude_current:
        scores = pd.Series(np.nan, index=values.index, name=values.name)
    elif center:
        scores = _centered_zscore(values, window, warmup)
    else:
        scores = _prior_zscore(values, window, warmup)
    if not exclude_current and correction == "sample":
        return scores
    return _adjust_scores(values, scores, window, center, warmup, exclude_current, correction)


def _prior_zscore(values, window, warmup):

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


def _clock_slot(times):
    return times - times.dt.normalize()


def _weekday(times):
    return times.dt.day_of_week


def _unseasonal(times):
    return None


_VOLUME_GROUPS = {
    "intraday": _clock_slot,
    "daily": _weekday,
    "weekly": _unseasonal,
    "monthly": _unseasonal,
    "quarterly": _unseasonal,
    "yearly": _unseasonal,
    "none": _unseasonal,
}


def normalize_volume(bars: pd.DataFrame, window: int, *, center: bool = False,
                     warmup: str = "nan", period: str = "intraday",
                     timezone: str = "America/New_York", exclude_current: bool = False,
                     correction: str = "sample") -> pd.DataFrame:
    """Score log volume by symbol and period-specific comparison group.

    Intraday bars require aware timestamps. Daily bars group by weekday.
    Weekly or longer bars and period="none" use all bars of each symbol.
    Naive daily timestamps are session dates. Aware daily timestamps
    represent instants converted to exchange time. Supply one frequency.
    Zero and missing volumes occupy a window slot with undefined log.
    """
    if period not in _VOLUME_GROUPS:
        raise ValueError(f"period must be one of {tuple(_VOLUME_GROUPS)}")
    times = bars["bar_start"]
    if not pd.api.types.is_datetime64_any_dtype(times):
        if pd.api.types.is_numeric_dtype(times):
            raise ValueError("convert numeric bar_start values to timestamps first")
        times = pd.to_datetime(times)
    if times.isna().any():
        raise ValueError("missing bar_start")
    if period in ("intraday", "daily"):
        if times.dt.tz is not None:
            times = times.dt.tz_convert(timezone).dt.tz_localize(None)
        elif period == "intraday":
            raise ValueError("intraday bar_start must be timezone-aware")
        if period == "daily":
            times = times.dt.normalize()
    volume = _numeric(bars["volume"])
    if (volume < 0).any():
        raise ValueError("negative volume")
    work = pd.DataFrame({
        "symbol": bars["symbol"] if "symbol" in bars else "",
        "local": times,
        "vol_log": np.log(volume.where(volume > 0)),
    }).reset_index(drop=True)
    if work["symbol"].isna().any() or work.duplicated(["symbol", "local"]).any():
        raise ValueError("missing symbol or duplicate local bar time")
    work = work.sort_values("local", ignore_index=False)
    order = work.index
    work = work.reset_index(drop=True)
    slots = _VOLUME_GROUPS[period](work["local"])
    groups = "symbol" if slots is None else ["symbol", slots]
    options = dict(window=window, center=center, warmup=warmup,
                   exclude_current=exclude_current, correction=correction)
    if work.empty:
        work["vol_z"] = zscore(work["vol_log"], **options)
    else:
        work["vol_z"] = work.groupby(groups, sort=False)["vol_log"].transform(
            zscore, **options
        )
    return work[["vol_log", "vol_z"]].set_axis(order).sort_index().set_axis(bars.index)


def rogers_satchell(bars: pd.DataFrame) -> pd.Series:
    """Return each candle's unannualized Rogers-Satchell variance contribution.

    Average contributions over equal-duration bars to estimate per-bar variance.
    Missing OHLC values propagate. No inter-bar or overnight term is included.
    """
    fields = ("open", "high", "low", "close")
    if not bars.columns.is_unique or not set(fields).issubset(bars):
        raise ValueError("expected unique columns including open, high, low and close")
    o, h, low, c = (_numeric(bars[key]) for key in fields)
    if any((s <= 0).any() for s in (o, h, low, c)):
        raise ValueError("observed prices must be positive")
    if ((low > h) | (o < low) | (o > h) | (c < low) | (c > h)).any():
        raise ValueError("inconsistent candle extremes")
    upper = np.log(h / o) * np.log(h / c)
    lower = np.log(low / o) * np.log(low / c)
    return (upper + lower).rename("rs_var")
