"""Offline, single-symbol study. See disruption.md for the sampling rules."""
import argparse
import math

import numpy as np
import pandas as pd


def score(bars, window=7, alpha=1., beta=1.):
    if window < 2 or not all(math.isfinite(x) and x > 0 for x in (alpha, beta)):
        raise ValueError("Need window >= 2 and positive finite prior parameters")
    low = bars.low
    event = low.diff().lt(0)
    count = event.rolling(window).sum()
    volatility = np.log(bars.close).diff().rolling(window).std()
    drawdown = bars.close / bars.close.rolling(window).max() - 1
    rows = []
    anchor = None
    for i in range(window, len(low)):
        if event.iloc[i]:
            anchor = i
            k = int(count.iloc[i])
            surprise = 0.
        if anchor is None:
            continue
        m = i - anchor
        if m:
            surprise += math.log1p((alpha + k) / (beta + window - k + m - 1))
        rows.append(dict(i=i, anchor=anchor, k=k, m=m, probability=math.exp(-surprise),
                         surprise=surprise, volatility=volatility.iloc[anchor],
                         drawdown=drawdown.iloc[anchor]))
    return pd.DataFrame(rows)


def study(bars, split, window=7, alpha=1., beta=1., neighbors=20, horizons=(1, 3, 5, 10, 20)):
    if neighbors < 1 or any(h < 1 for h in horizons):
        raise ValueError("Neighbors and horizons must be positive")
    dates = pd.to_datetime(bars.date, errors="raise")
    if dates.isna().any() or not dates.is_monotonic_increasing or not dates.is_unique:
        raise ValueError("Supply unique ascending session dates")
    prices = bars[["open", "high", "low", "close"]]
    if (not np.isfinite(prices).all().all() or (prices <= 0).any().any()
            or (prices.high != prices.max(axis=1)).any()
            or (prices.low != prices.min(axis=1)).any()
            or not np.isfinite(bars.volume).all() or (bars.volume < 0).any()):
        raise ValueError("Invalid OHLCV")
    features = score(bars, window, alpha, beta)
    if features.empty:
        return pd.DataFrame()
    features["date"] = dates.iloc[features.i].to_numpy()
    signals = features[features.m > 0].copy()
    keys = ["drawdown", "volatility"]
    cutoff = dates.searchsorted(pd.Timestamp(split))
    output = []
    for h in horizons:
        returns = bars.close.shift(-h) / bars.open.shift(-1) - 1
        signals["forward"] = returns.iloc[signals.i].to_numpy()
        train = signals[signals.date < pd.Timestamp(split)]
        for row in signals[signals.date >= pd.Timestamp(split)].itertuples():
            if pd.isna(row.forward):
                continue
            pool = train[(train.i + h < row.anchor) & (train.i + h < cutoff)]
            if len(pool) < neighbors:
                continue
            scale = pool[keys].std(ddof=0).replace(0, np.inf)
            distance = ((pool[keys] - [row.drawdown, row.volatility]) / scale).pow(2).sum(axis=1)
            matches = pool.loc[distance.nsmallest(neighbors).index]
            output.append(dict(date=row.date, reference=dates.iloc[row.anchor], horizon=h,
                               k=row.k, m=row.m, probability=row.probability, surprise=row.surprise,
                               forward=row.forward, control=matches.forward.mean(),
                               excess=row.forward - matches.forward.mean(),
                               percentile=(pool.surprise <= row.surprise).mean()))
    return pd.DataFrame(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv")
    parser.add_argument("--split", required=True)
    parser.add_argument("--window", type=int, default=7)
    parser.add_argument("--neighbors", type=int, default=20)
    parser.add_argument("--alpha", type=float, default=1.)
    parser.add_argument("--beta", type=float, default=1.)
    parser.add_argument("--summary", action="store_true")
    args = vars(parser.parse_args())
    data = pd.read_csv(args.pop("csv"))
    summary = args.pop("summary")
    result = study(data, **args)
    if result.empty:
        parser.error("No mature test observations with enough historical matches")
    if summary:
        result["quartile"] = np.ceil(4 * result.percentile).clip(1, 4).astype(int)
        result = result.groupby(["horizon", "quartile"], as_index=False).agg(
            observations=("forward", "size"), mean=("forward", "mean"),
            median=("forward", "median"), p10=("forward", lambda x: x.quantile(.1)),
            p90=("forward", lambda x: x.quantile(.9)), mean_excess=("excess", "mean"))
    print(result.to_csv(index=False), end="")
