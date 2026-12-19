"""Candle breakout labels for one instrument in chronological order."""

from numbers import Integral

import pandas as pd

from .normalization import _numeric


def _trend(history, window, field):
    if isinstance(window, bool) or not isinstance(window, Integral) or window < 1:
        raise ValueError("window must be a positive integer")
    if not isinstance(history, pd.DataFrame):
        raise TypeError("history must be a DataFrame")
    if not history.columns.is_unique:
        raise ValueError("duplicate columns")
    for labels in (history.index, history.get("datetime")):
        if labels is not None and (not labels.is_unique or not labels.is_monotonic_increasing):
            raise ValueError("candles must be strictly increasing")

    extreme = _numeric(history[field])
    close = _numeric(history["close"])
    prior = extreme.shift(1).rolling(window)
    level = prior.max() if field == "high" else prior.min()

    def beyond(values):
        result = values.gt(level) if field == "high" else values.lt(level)
        return result.astype("boolean").mask(level.isna() | values.isna())

    return pd.DataFrame({
        f"has_new_{field}": beyond(extreme),
        f"closed_new_{field}": beyond(close),
    })


def trend_higher_high(history: pd.DataFrame, window: int = 1) -> pd.DataFrame:
    """Compare high and close strictly against the preceding window's highest high.

    Return has_new_high and closed_new_high on the input index. Labels are
    nullable booleans. Missing comparisons and incomplete windows yield NA.
    """
    return _trend(history, window, "high")


def trend_lower_low(history: pd.DataFrame, window: int = 1) -> pd.DataFrame:
    """Compare low and close strictly against the preceding window's lowest low.

    Return has_new_low and closed_new_low on the input index. Labels are
    nullable booleans. Missing comparisons and incomplete windows yield NA.
    """
    return _trend(history, window, "low")
