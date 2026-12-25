"""Causal, instrument-local price-level context for intraday candles."""

from numbers import Integral, Real

import numpy as np
import pandas as pd

from .normalization import _c4, _numeric
from .trend_labels import _ordered_work


def expanding_volume_profile(bars: pd.DataFrame, *, bin_bps=10,
                             min_periods=60) -> pd.DataFrame:
    """Score each close against its symbol's preceding OHLCV volume profile.

    Fixed logarithmic price bins have equal relative width. Allocate each
    preceding bar's volume equally across bins intersecting its high-low
    range (an OHLCV approximation, not transaction-level volume at price).
    Return bin mass share, mid-bin cumulative mass percentile, and sample
    z-score across all bins spanning the preceding positive-volume history,
    including empty bins. The current candle is added only after scoring.
    Missing bars do not update the profile. The output preserves input order.
    """
    if (isinstance(bin_bps, bool) or not isinstance(bin_bps, Real)
            or not np.isfinite(bin_bps) or bin_bps <= 0):
        raise ValueError("bin_bps must be finite and positive")
    if isinstance(min_periods, bool) or not isinstance(min_periods, Integral) or min_periods < 1:
        raise ValueError("min_periods must be a positive integer")

    work = _ordered_work(bars, ["high", "low", "close", "volume"])
    for field in ("high", "low", "close", "volume"):
        work[field] = _numeric(work[field])
    if ((work[["high", "low", "close"]] <= 0).any().any()
            or (work.volume < 0).any()
            or (work.low > work.high).any()
            or (work.close < work.low).any()
            or (work.close > work.high).any()):
        raise ValueError("expected positive, consistent OHLC and nonnegative volume")

    width = np.log1p(bin_bps / 10000)
    result = np.full((len(work), 3), np.nan)
    for _, group in work.groupby("symbol", sort=False):
        prices = group[["low", "high", "close"]].to_numpy()
        bins = np.floor(np.log(prices) / width)
        finite = bins[np.isfinite(bins)]
        if not len(finite):
            continue
        # Allocation bounds affect storage only; reference moments use
        # exclusively the min/max of previously ingested bars.
        offset = int(finite.min())
        size = int(finite.max()) - offset + 1
        if size > 2_000_000:
            raise ValueError("price profile exceeds two million bins; increase bin_bps")
        profile = np.zeros(size)
        total = sum_sq = 0.0
        count = 0
        seen_lo, seen_hi = size, -1
        for pos, (low, high, close), volume in zip(group.index, bins, group.volume):
            if count >= min_periods and np.isfinite(close):
                j = int(close) - offset
                mass = profile[j]
                n = seen_hi - seen_lo + 1
                result[pos, 0] = mass / total
                result[pos, 1] = (profile[seen_lo:min(j, seen_hi + 1)].sum()
                                  + .5 * mass) / total if j >= seen_lo else 0.0
                if n > 1:
                    variance = (sum_sq - total * total / n) / (n - 1)
                    if variance > np.finfo(float).eps * max(sum_sq, 1e-300) / n:
                        result[pos, 2] = (mass - total / n) / np.sqrt(variance)
            if not np.isfinite([low, high, close, volume]).all() or volume <= 0:
                continue
            lo, hi = int(low) - offset, int(high) - offset
            region = profile[lo:hi + 1]
            amount = volume / len(region)
            sum_sq += 2 * amount * region.sum() + len(region) * amount**2
            region += amount
            total += volume
            count += 1
            seen_lo, seen_hi = min(seen_lo, lo), max(seen_hi, hi)

    return pd.DataFrame(result, index=bars.index,
                        columns=["profile_volume_share", "profile_percentile", "profile_z"])


def daily_sma_distances(bars: pd.DataFrame, daily: pd.DataFrame,
                        windows=(9, 21, 50, 100, 200), *,
                        reference_window=None, correction="c4",
                        timezone="America/New_York") -> pd.DataFrame:
    """Distances from prior completed daily SMAs, with stock-local z-scores.

    Intraday bars need timezone-aware bar_start and close; daily data needs
    naive session_date labels and close. Both include symbol, or both omit it.
    Missing scheduled daily sessions should be explicit NaN rows. For each
    window k, the reference distribution is the trailing k completed daily
    distances (daily close / its preceding-day SMA - 1), or reference_window
    if specified. The intraday simple distance uses the latest completed SMA.
    Current-session daily close never participates, even at the final bar.
    """
    windows = tuple(windows)
    if (not windows or len(set(windows)) != len(windows)
            or any(isinstance(k, bool) or not isinstance(k, Integral) or k < 2 for k in windows)):
        raise ValueError("windows must be distinct integers >= 2")
    if reference_window is not None and (isinstance(reference_window, bool)
            or not isinstance(reference_window, Integral) or reference_window < 2):
        raise ValueError("reference_window must be an integer >= 2")
    if correction not in ("c4", "none"):
        raise ValueError("correction must be c4 or none")
    if ("symbol" in bars) != ("symbol" in daily):
        raise ValueError("both inputs must either include or omit symbol")
    if "bar_start" not in bars or not isinstance(bars.bar_start.dtype, pd.DatetimeTZDtype):
        raise ValueError("bar_start must be timezone-aware")
    if not {"session_date", "close"}.issubset(daily) or not daily.columns.is_unique:
        raise ValueError("daily requires session_date and close")
    work = _ordered_work(bars, ["close"])
    work["session_date"] = bars.bar_start.dt.tz_convert(timezone).dt.tz_localize(None).dt.normalize().iloc[work.index].array
    work["close"] = _numeric(work.close)
    days = daily[["session_date", "close"]].reset_index(drop=True).copy()
    days["symbol"] = daily.symbol.array if "symbol" in daily else ""
    days["session_date"] = pd.to_datetime(days.session_date, errors="raise")
    if (isinstance(days.session_date.dtype, pd.DatetimeTZDtype)
            or not days.session_date.eq(days.session_date.dt.normalize()).all()
            or days[["session_date", "symbol"]].isna().any().any()
            or days.duplicated(["symbol", "session_date"]).any()):
        raise ValueError("daily needs unique, nonmissing, naive session-date labels")
    days["close"] = _numeric(days.close)
    if (work.close <= 0).any() or (days.close <= 0).any():
        raise ValueError("close must be positive")

    columns = [name for k in windows for name in
               (f"sma_{k}", f"sma_{k}_return", f"sma_{k}_z")]
    result = np.full((len(bars), len(columns)), np.nan)
    daily_groups = dict(tuple(days.groupby("symbol", sort=False)))
    for symbol, group in work.groupby("symbol", sort=False):
        if symbol not in daily_groups:
            continue
        history = daily_groups[symbol].sort_values("session_date")
        index = np.searchsorted(history.session_date.to_numpy(),
                                group.session_date.to_numpy(), side="left") - 1
        valid = index >= 0
        rows = group.index.to_numpy()[valid]
        i = index[valid]
        close = group.close.to_numpy()[valid]
        for col, k in enumerate(windows):
            ref = reference_window or k
            sma = history.close.rolling(k, min_periods=k).mean()
            distance = history.close / sma.shift() - 1
            mean = distance.rolling(ref, min_periods=ref).mean()
            sd = distance.rolling(ref, min_periods=ref).std(ddof=1)
            # Constant reference distances have no meaningful z-score.
            spread = distance.rolling(ref, min_periods=ref).max() - distance.rolling(ref, min_periods=ref).min()
            sd = sd.where(spread.gt(0) & sd.gt(0))
            if correction == "c4":
                sd = sd / _c4(ref)
            level = sma.to_numpy()[i]
            r = close / level - 1
            result[rows, 3 * col:3 * col + 3] = np.column_stack(
                (level, r, (r - mean.to_numpy()[i]) / sd.to_numpy()[i]))
    return pd.DataFrame(result, index=bars.index, columns=columns)
