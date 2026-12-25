# Returns and rolling z-scores

Use one instrument per DataFrame, ordered oldest first with a unique increasing
index. If a datetime column is present, it must also increase strictly.
Only the selected lowercase price fields are required.

```python
import pandas as pd
from tradeplans import analytics

history = pd.DataFrame({
    "open":  [100, 80, 106, 97],
    "high":  [115, 105, 108, 99],
    "low":   [98, 78, 91, 90],
    "close": [110, 100, 95, 98],
})

moves = analytics.returns(history)
moves["pooled"] = analytics.zscore(moves["return"], window=2)
moves["separate"] = moves.groupby("kind")["return"].transform(
    analytics.zscore, window=2
)
highs = analytics.returns(history, start="high", end="high", lag=1)
ranges = analytics.returns(history, start="low", end="high")
opens = analytics.returns(history, mode="open_to_open", terminal="close")
print(moves)
```

## Price intervals

Returns default to the natural log of end price divided by start price.
Use `method="simple"` for the ratio minus one. Log returns add across
contiguous intervals. Simple returns compound by multiplying one plus each return.

| mode | Start | End |
| --- | --- | --- |
| between | Previous close | Current open |
| within | Current open | Current close |
| both (default) | Between then within | Two rows per candle |
| open_to_open | Previous open | Current open |
| close_to_close | Previous close | Current close |

For custom ratios, omit mode and set start and end independently to open,
high, low or close. The start comes from the same candle by default, or
the preceding candle with lag=1. High and low reveal no intrabar ordering.
Low to high measures log range and reversing the fields negates it.
Neither establishes a tradable path. Observed prices must be finite and
positive. Missing endpoints yield NaN without filling or skipping candles.

## When a return becomes available

The output keeps the **ending** candle index. Use phase to distinguish
rows with the same index. Open is available first. Treat high, low and close
as known only at candle completion. Supply both open_time and close_time
columns for exact available_at values. Otherwise the index identifies the
candle and phase identifies the event. A candle label alone can be too early
for a backtest. Keep the original row order when events share a timestamp.

Adjacent returns begin with NaN because the first candle has no predecessor.
For open_to_open, the last regular row ends at the final open. There is no
forward observation starting there until another open arrives. To finish the
path at the last actual close, terminal="close" appends a row with kind
terminal. This is a shorter interval. Use the default terminal="missing"
for consistent intervals across successive data snapshots. Input prices stay intact.

## Window semantics

The score subtracts the mean of the preceding N rows and divides by their
sample standard deviation (ddof=1). N is an integer of at least two. The
current row never contributes to its own reference window. Missing rows
consume a slot. The score is NaN for a missing current value, incomplete
window or zero variance. In the example, pooled uses the last two rows
across both kinds. Separate uses two prior observations of the same kind.

Euan Sinclair's *Volatility Trading* (2008), chapter 2, motivates log returns
and separating overnight and intraday moves. Tradeplans generalizes these
intervals to arbitrary candles and defines the rolling score independently.

### Optional warm-up policies

The default `warmup="nan"` leaves the first N rows missing.
With `warmup="expanding"`, a score can start at observation three using
all preceding observations until N are available. Every reference row
must be present and the sample standard deviation must be positive.

For retrospective plots, use
`analytics.zscore(moves["return"], window=60, warmup="backfill")`
on a series with a complete first window. Each of the first N values
gets its own score using the first N values' shared mean and sample
standard deviation. This uses future information. Exclude those scores
from predictive evaluation. Short, incomplete or constant initial windows
stay missing. No later gaps are filled. All policies agree from row N+1.

### Centered windows for retrospective analysis

Pass `center=True` to include the observation being scored. This changes
both the reference interval and the interpretation of extreme scores.
It uses future data when available, so avoid it for live signals or
predictive backtests. The preceding sections describe `center=False`.

```python
scores = analytics.zscore(r, window=5, center=True, warmup="expanding")
```

For seven observations and a window of five, the reference rows are
numbered from one and include both endpoints.

| warmup | Row 1 | Row 2 | Row 4 | Row 6 | Row 7 |
| --- | --- | --- | --- | --- | --- |
| nan | unavailable | unavailable | 2–6 | unavailable | unavailable |
| expanding | 1–3 | 1–4 | 2–6 | 4–7 | 5–7 |
| backfill | 1–5 | 1–5 | 2–6 | 3–7 | 3–7 |

With an even window of 60, pandas places 30 earlier rows and 29 later
rows around the current row. Use 61 for 30 on each side. Only expanding
can score a series shorter than the requested width. Missing observations
inside a reference window, fewer than two rows or zero variance yield NaN.
Backfill reuses parameters at the boundaries and never copies scores.

### Intraday volume

```python
bars[["vol_log", "vol_z"]] = analytics.normalize_volume(
    bars, window=60, timezone="America/New_York", center=False, warmup="nan"
)
```

Pass one frequency at a time. Use timezone-aware bar_start values, volume
in consistent units and a symbol column for multiple instruments. Each 09:30
bar is compared with preceding 09:30 bars for that symbol across sessions,
even across daylight saving changes. The transform applies natural log to
volume before using the same zscore policies above. Missing sessions are
skipped. Explicit missing or zero volumes invalidate their log and any
reference window containing it. Negative volumes raise an error.
The output retains the input index and order. No price data is required.

### Candle breakout labels

```python
for labeler in (analytics.trend_higher_high, analytics.trend_lower_low):
    labels = labeler(bars, window=12)
    bars[labels.columns] = labels
```

Each candle compares with the preceding 12 bars of its own symbol.
For a prior highest high of 110, a high of 112 and close of 110 give
has_new_high=True and closed_new_high=False. A close above 110 confirms
the breakout. The low flags use strict comparisons below the prior lowest
low. An outside bar can break both levels. OHLC cannot establish which
break occurred first. Close flags become available at candle completion.

Use window=1 for consecutive candle comparisons. Windows span sessions.
Order comes from bar_start, datetime, a DatetimeIndex or finally row order.
The output preserves input order and index. Nullable booleans distinguish
incomplete reference windows and missing measurements from False.

### Close-to-close direction

```python
bars["has_higher_close"] = analytics.trend_higher_close(bars)["has_higher_close"]
bars["has_lower_close"] = analytics.trend_lower_close(bars)["has_lower_close"]
```

Each label compares the current close strictly with the previous observed
close of the same symbol, not with the current open or a rolling extreme.
Equal closes are False in both directions. Only close is required; the
ordering and symbol rules above also apply. The first observation and a
comparison involving a missing close return nullable Boolean NA.
Comparisons span sessions and do not infer omitted candles from timestamps.

### Rogers–Satchell variance

For equal-duration candles from one instrument in time order:

```python
rs = analytics.rogers_satchell(bars)
variance = rs.rolling(20).mean()
volatility = variance ** 0.5
rs_z = analytics.zscore(rs, window=60)
```

Each contribution is ln(H/O) ln(H/C) + ln(L/O) ln(L/C). It excludes
inter-bar gaps. A candle opening at its low and closing at its high
contributes zero. With the same range, a return to the opening low
contributes ln(H/L) squared. Neither observation reveals the entire path.
Standardize contributions directly to retain zero values. A rolling mean
estimates per-bar variance and its square root gives unannualized volatility.

### Selecting the volume baseline

Pass one frequency per call. The period registry controls grouping only.
It does not aggregate candles or infer frequency from irregular timestamps.

| period | Reference group within each symbol |
| --- | --- |
| intraday (default) | Same exchange-local clock time |
| daily | Same exchange-local weekday |
| weekly, monthly, quarterly, yearly, none | All observations in chronological order |

```python
daily_scores = analytics.normalize_volume(daily, window=12, period="daily")
weekly_scores = analytics.normalize_volume(weekly, window=12, period="weekly")
```

A Monday uses the preceding 12 observed Mondays. A holiday consumes no
slot. Weekly windows count 12 weekly bars even when holidays shift dates.
Use period="none" to disable seasonal grouping at any frequency.
Intraday timestamps must be timezone-aware. For daily data, use naive
session dates or aware instants falling on the intended exchange date.
If UTC midnight encodes a date label, strip the timezone without conversion
before calling to avoid moving the label to the previous New York day.

### Finite-sample SD and leave-one-out scoring

```python
options = dict(correction="c4", exclude_current=True)
z = analytics.zscore(r, window=61, center=True, warmup="expanding", **options)
volume = analytics.normalize_volume(bars, 60, period="intraday", **options)
```

Both APIs default to correction="sample" and exclude_current=False.
Exclusion removes the scored position after choosing the reference window.
It preserves equal-valued neighbors. A full centered window of 61 uses
60 neighbors. A trailing window already excludes the target, except for
retrospective backfill rows. Backfill chooses the nearest full window and
then removes the target if present. Each such fit can therefore differ.
Fewer than two remaining observations, missing data or zero spread yield NaN.
Centering and backfill can still use future data.

For n remaining observations, c4(n) = sqrt(2/(n−1)) Γ(n/2)/Γ((n−1)/2).
The adjusted SD is sample SD divided by c4(n), so scores multiply by c4(n).
This corrects SD bias under independent Gaussian sampling. It does not
guarantee calibrated tails for empirical returns, volumes or variance
features. See Sinclair, Volatility Trading (2008), chapter 2, adapting
the factor to the sample variance denominator n−1.

## Price-level context

```python
profile = analytics.expanding_volume_profile(bars, bin_bps=10, min_periods=60)
sma = analytics.daily_sma_distances(bars, daily, windows=(9, 21, 50, 100, 200))
```

These functions accept multiple instruments with a `symbol` column and preserve
input row order. The expanding volume profile uses fixed log-price bins and
allocates each bar's volume equally among the bins touched by its low-high
range. This is an OHLCV approximation of volume at price. At each close it
reports the prior profile's mass share, mid-bin cumulative percentile, and
z-score of the current bin's mass across all previously spanned bins including
empty bins. No current or future candle updates the reference before scoring.

Daily SMA features require timezone-aware intraday `bar_start` and native
daily `session_date` (timezone-naive exchange date) and `close`. The SMA is
computed through the session strictly preceding the current intraday session.
For each window, the raw distance is `(close - SMA) / SMA`, and its z-score uses
the preceding completed daily distances from their own prior-day SMAs. The
reference window defaults to the SMA horizon; set `reference_window` to
override it. Missing scheduled daily sessions should be supplied as NaN
closes, preventing incomplete windows from silently spanning missing sessions.
With the default reference window a 200-day SMA z-score needs 400 preceding
daily closes. All distances are signed and dimensionless; none uses a
cross-stock price level.
