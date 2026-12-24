"""Candle extremes, close confirmations and close-to-close directions."""

from numbers import Integral

import pandas as pd

from .normalization import _numeric


def trend_higher_high(bars: pd.DataFrame, window: int) -> pd.DataFrame:
    """Flag high and close strictly above the preceding window's highest high."""
    return _labels(bars, window, "high")


def trend_lower_low(bars: pd.DataFrame, window: int) -> pd.DataFrame:
    """Flag low and close strictly below the preceding window's lowest low."""
    return _labels(bars, window, "low")


def trend_higher_close(bars: pd.DataFrame) -> pd.DataFrame:
    """Flag closes strictly above the previous observed close of the same symbol."""
    return _close_labels(bars, higher=True)


def trend_lower_close(bars: pd.DataFrame) -> pd.DataFrame:
    """Flag closes strictly below the previous observed close of the same symbol."""
    return _close_labels(bars, higher=False)


def _ordered_work(bars, fields):
    if not isinstance(bars, pd.DataFrame) or not bars.columns.is_unique:
        raise ValueError("expected a DataFrame with unique columns")
    if not set(fields).issubset(bars):
        raise ValueError(f"expected {' and '.join(fields)} columns")

    # Compute in chronological order and restore original positions, even
    # when several instruments share the same timestamp index.
    work = bars[fields].reset_index(drop=True)
    work["symbol"] = bars["symbol"].array if "symbol" in bars else ""
    time = next((key for key in ("bar_start", "datetime") if key in bars), None)
    if time:
        work["time"] = bars[time].array
    elif isinstance(bars.index, pd.DatetimeIndex):
        work["time"] = bars.index
    else:
        work["time"] = work.index
    keys = ["symbol", "time"]
    if work[keys].isna().any().any() or work.duplicated(keys).any():
        raise ValueError("missing symbol/time or duplicate candle")
    return work.sort_values("time")


def _close_labels(bars, higher):
    work = _ordered_work(bars, ["close"])
    close = _numeric(work["close"])
    prior = close.groupby(work["symbol"], sort=False).shift()
    flag = close.gt(prior) if higher else close.lt(prior)
    name = "has_higher_close" if higher else "has_lower_close"
    labels = flag.astype("boolean").mask(close.isna() | prior.isna())
    return labels.rename(name).to_frame().sort_index().set_axis(bars.index)


def _labels(bars, window, field):
    if isinstance(window, bool) or not isinstance(window, Integral) or window < 1:
        raise ValueError("window must be a positive integer")
    work = _ordered_work(bars, [field, "close"])
    extreme = _numeric(work[field])
    close = _numeric(work["close"])
    higher = field == "high"
    if (close.gt(extreme) if higher else close.lt(extreme)).any():
        raise ValueError(f"close outside candle {field}")
    prior = extreme.groupby(work["symbol"], sort=False).shift()
    reducer = "max" if higher else "min"
    level = prior.groupby(work["symbol"], sort=False).transform(
        lambda x: x.rolling(window).agg(reducer)
    )

    def breaks(values):
        flag = values.gt(level) if higher else values.lt(level)
        return flag.astype("boolean").mask(values.isna() | level.isna())

    return pd.DataFrame({
        f"has_new_{field}": breaks(extreme),
        f"closed_new_{field}": breaks(close),
    }).sort_index().set_axis(bars.index)
