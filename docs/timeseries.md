# Persistent time series (0.3.0)

```python
from tradeplans.analytics import timeseries
report = timeseries.populate(watchlist="semiconductors", period="5y", frequency="daily")
df = timeseries.get(watchlist="semiconductors")
prices = df.pivot(index="datetime", columns="symbol", values="close")
correlations = prices.pct_change(fill_method=None).corr()
timeseries.populate(watchlist="semiconductors", incremental=True)
timeseries.status(watchlist="semiconductors")
```

Symbols can be a string, iterable or DataFrame containing symbol. Watchlist membership is deduplicated by provider symbol, and never duplicates storage. Source, asset type, frequency and extended-hours mode are separate keys. Supported frequencies are daily, weekly, monthly, 1m/5m/10m/15m/30m. Default rolling window is 5y or 10d for minute bars; period/frequency combinations follow the existing Schwab adapter. Explicit start/end accept ISO dates (UTC midnight), timezone-aware datetimes or epoch milliseconds; query bounds are inclusive start/exclusive end. Incremental requests overlap the last stored candle and do not repair historical gaps; rerun full population for backfill/corrections. Provider availability and retention may limit the returned range. Latest bar may be incomplete. No synthetic gap filling, adjustment guarantees, trading-calendar completeness claims or automatic scheduling. Each successful response is validated and committed atomically; failure leaves old candles intact and records error. A failed request does not abort other symbols. Database errors propagate. Default sequential pacing 0.25s is configurable, not a verified rate limit. No order submission.

CLI: tradeplans timeseries populate|get|status [SYMBOL ...] --watchlist NAME --frequency daily --json. Populate accepts --period, --incremental, --delay. Populate/get accept --start and --end. All accept --extended-hours. JSON output uses ISO timestamps for get/status; population report first/last are epoch milliseconds. Nonzero exit on partial population failure.

Migrate existing databases with tradeplans db migrate. Candle storage is included in normal SQLite backups.
