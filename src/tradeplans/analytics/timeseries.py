"""Persistent provider-native OHLCV history; instrument-level, never watchlist-level."""
from datetime import date, datetime, timezone
import math
import re
import time
import pandas as pd

from tradeplans.brokers.schwab.api import SchwabAPIError
from tradeplans.brokers.schwab.auth import AuthError
from tradeplans.brokers.schwab.market_data import (
    get_price_history, _epoch_ms, _symbol, PERIODS, FREQUENCIES, PERIOD_FREQUENCIES,
)
from tradeplans.store.watchlists import WatchlistStore

SOURCE = "Schwab"
_COLUMNS = ["symbol", "asset_type", "source", "frequency_type", "frequency",
            "extended_hours", "datetime", "open", "high", "low", "close",
            "volume", "retrieved_at"]


def _frequency(value):
    if value in ("daily", "weekly", "monthly"):
        return value, 1
    if isinstance(value, str):
        match = re.fullmatch(r"(1|5|10|15|30)m", value)
        if match:
            return "minute", int(match.group(1))
    raise ValueError("frequency must be daily, weekly, monthly, 1m, 5m, 10m, 15m or 30m")


def _period(value, frequency_type):
    match = re.fullmatch(r"([1-9][0-9]*)([dmy])", value) if isinstance(value, str) else None
    if not match:
        raise ValueError("period must be a Schwab-supported interval such as 5y or 10d")
    number, unit = int(match.group(1)), match.group(2)
    kind = {"d":"day", "m":"month", "y":"year"}[unit]
    if number not in PERIODS[kind] or frequency_type not in PERIOD_FREQUENCIES[kind]:
        raise ValueError("Unsupported period/frequency combination")
    return kind, number


def _range(start, end):
    def convert(value):
        if isinstance(value, str):
            value = date.fromisoformat(value)
        return _epoch_ms(value)
    a, b = convert(start), convert(end)
    if a is not None and b is not None and a >= b:
        raise ValueError("start must precede end")
    return a, b


def _targets(store, symbols, watchlist):
    if symbols is None and watchlist is None:
        raise ValueError("Provide symbols or watchlist")
    targets = {}
    if isinstance(symbols, str):
        symbols = [symbols]
    if isinstance(symbols, pd.DataFrame):
        symbols = symbols["symbol"].tolist()
    for symbol in symbols or ():
        canonical = _symbol(symbol)
        targets[canonical] = "INDEX" if canonical.startswith("$") else "EQUITY"
    if watchlist is not None:
        for row in store.members(watchlist):
            if row["asset_type"] not in {"EQUITY", "INDEX"}:
                raise ValueError(f"Unsupported price-history asset type: {row['asset_type']}")
            canonical = _symbol(row["symbol"])
            kind = "INDEX" if canonical.startswith("$") else row["asset_type"]
            if canonical in targets and targets[canonical] != kind:
                raise ValueError(f"Conflicting asset type for {canonical}")
            targets[canonical] = kind
    if not targets:
        raise ValueError("No instruments selected")
    return sorted(targets.items())


def _validate(response, symbol):
    if not isinstance(response, dict) or not isinstance(response.get("symbol"), str) or _symbol(response["symbol"]) != symbol:
        raise ValueError("Price history response symbol mismatch")
    candles = response.get("candles")
    if not isinstance(candles, list) or not candles:
        raise ValueError("No candles returned")
    rows = {}
    for bar in candles:
        if not isinstance(bar, dict):
            raise ValueError("Invalid candle")
        stamp = bar.get("datetime")
        volume = bar.get("volume")
        values = tuple(bar.get(key) for key in ("open", "high", "low", "close"))
        if type(stamp) is not int or not 0 <= stamp < 2**63:
            raise ValueError("Invalid candle timestamp")
        if type(volume) is not int or not 0 <= volume < 2**63:
            raise ValueError("Invalid candle volume")
        if any(type(v) not in (int, float) or not math.isfinite(v) for v in values):
            raise ValueError("Invalid OHLC value")
        opening, high, low, closing = values
        if high < max(opening, low, closing) or low > min(opening, closing):
            raise ValueError("Inconsistent OHLC values")
        record = (*values, volume)
        if stamp in rows and rows[stamp] != record:
            raise ValueError("Conflicting duplicate candle timestamp")
        rows[stamp] = record
    return [(stamp, *rows[stamp]) for stamp in sorted(rows)]


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _metadata(store, key, stamp, error=None):
    store.db.execute(
        "INSERT INTO price_history_refresh VALUES (?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(instrument_id,source,frequency_type,frequency,extended_hours) DO UPDATE SET "
        "last_attempt=excluded.last_attempt,last_success=COALESCE(excluded.last_success,last_success),"
        "status=excluded.status,error=excluded.error WHERE excluded.last_attempt >= last_attempt",
        (*key, stamp, stamp if error is None else None, "success" if error is None else "failed", error))


def populate(symbols=None, *, watchlist=None, period=None, frequency="daily",
             start=None, end=None, extended_hours=False, incremental=False,
             path=None, delay=0.25, progress=None, history_loader=None):
    """Fetch each instrument once, atomically upserting returned candles.

    Default retrieves the requested rolling window (5y daily or 10d minute).
    Incremental mode overlaps the last stored candle; use full refresh for
    backfill and historical corrections. No guarantee of gap-free coverage.
    """
    kind, size = _frequency(frequency)
    period_type, count = _period(period or ("10d" if kind == "minute" else "5y"), kind)
    a, b = _range(start, end)
    if type(extended_hours) is not bool:
        raise ValueError("extended_hours must be boolean")
    if not isinstance(delay, (float,int)) or not math.isfinite(delay) or delay < 0:
        raise ValueError("delay must be finite and nonnegative")
    if progress is not None and not callable(progress):
        raise ValueError("progress must be callable")
    if incremental and (a is not None or b is not None):
        raise ValueError("Incremental mode cannot be combined with explicit bounds")
    loader = history_loader or get_price_history
    results = []
    with WatchlistStore(path) as store:
        targets = _targets(store, symbols, watchlist)
        for index, (symbol, asset_type) in enumerate(targets):
            ident = store.register_instrument(symbol, asset_type=asset_type)
            key = (ident, SOURCE, kind, size, int(extended_hours))
            latest = store.db.execute(
                "SELECT MAX(timestamp_ms) FROM price_candles WHERE instrument_id=? AND source=? "
                "AND frequency_type=? AND frequency=? AND extended_hours=?", key).fetchone()[0]
            if index and delay:
                time.sleep(delay)
            stamp = _now()
            outcome = {"symbol":symbol, "status":"loaded", "received":0, "first":None,
                       "last":None, "error":None}
            try:
                request_start = latest if incremental and latest is not None else a
                response = loader(symbol, period_type=period_type, period=count,
                    frequency_type=kind, frequency=size, start=request_start, end=b,
                    extended_hours=extended_hours)
                rows = _validate(response, symbol)
                rows = [row for row in rows if (request_start is None or row[0] >= request_start)
                        and (b is None or row[0] < b)]
                if not rows:
                    raise ValueError("No candles within requested bounds")
                with store.db:
                    store.db.execute("BEGIN IMMEDIATE")
                    store.db.executemany(
                        "INSERT INTO price_candles VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(instrument_id,source,frequency_type,frequency,extended_hours,timestamp_ms) "
                        "DO UPDATE SET open=excluded.open,high=excluded.high,low=excluded.low,"
                        "close=excluded.close,volume=excluded.volume,retrieved_at=excluded.retrieved_at "
                        "WHERE excluded.retrieved_at >= price_candles.retrieved_at",
                        [(*key,*row,stamp) for row in rows])
                    _metadata(store,key,stamp)
                outcome.update(received=len(rows), first=rows[0][0], last=rows[-1][0])
            except (SchwabAPIError, AuthError, ValueError, TypeError, OverflowError) as exc:
                outcome.update(status="failed", error=str(exc))
                with store.db:
                    _metadata(store,key,stamp,str(exc))
            results.append(outcome)
            if progress is not None:
                progress(outcome.copy())
    return pd.DataFrame(results)


def get(symbols=None, *, watchlist=None, frequency="daily", extended_hours=False,
        start=None, end=None, path=None):
    """Local-only long-form OHLCV DataFrame; datetime is UTC-aware."""
    kind, size = _frequency(frequency)
    a, b = _range(start, end)
    frames = []
    with WatchlistStore(path) as store:
        for symbol, asset_type in _targets(store, symbols, watchlist):
            sql = ("SELECT i.symbol,i.asset_type,c.source,c.frequency_type,c.frequency,c.extended_hours,"
                   "c.timestamp_ms AS datetime,c.open,c.high,c.low,c.close,c.volume,c.retrieved_at "
                   "FROM price_candles c JOIN instruments i ON i.id=c.instrument_id "
                   "WHERE i.symbol=? AND i.asset_type=? AND c.source=? AND c.frequency_type=? "
                   "AND c.frequency=? AND c.extended_hours=?")
            params = [symbol,asset_type,SOURCE,kind,size,int(extended_hours)]
            for op, bound in ((">=",a),("<",b)):
                if bound is not None:
                    sql += f" AND c.timestamp_ms {op} ?"
                    params.append(bound)
            frames.append(pd.read_sql_query(sql+" ORDER BY c.timestamp_ms",store.db,params=params))
    frame = pd.concat(frames,ignore_index=True) if frames else pd.DataFrame(columns=_COLUMNS)
    frame["datetime"] = pd.to_datetime(frame["datetime"],unit="ms",utc=True)
    frame["extended_hours"] = frame["extended_hours"].astype(bool)
    return frame


def status(symbols=None, *, watchlist=None, frequency="daily", extended_hours=False, path=None):
    """Report stored range, candle count and most recent retrieval outcome."""
    kind, size = _frequency(frequency)
    rows = []
    with WatchlistStore(path) as store:
        for symbol, asset_type in _targets(store,symbols,watchlist):
            key = (SOURCE,kind,size,int(extended_hours))
            ident = store.db.execute("SELECT id FROM instruments WHERE symbol=? AND asset_type=?",
                                     (symbol,asset_type)).fetchone()
            row = dict(symbol=symbol,asset_type=asset_type,count=0,first=None,last=None,
                       last_attempt=None,last_success=None,status=None,error=None)
            if ident is not None:
                params = (ident[0],*key)
                coverage = store.db.execute(
                    "SELECT COUNT(*) AS count,MIN(timestamp_ms) AS first,MAX(timestamp_ms) AS last "
                    "FROM price_candles WHERE instrument_id=? AND source=? AND frequency_type=? "
                    "AND frequency=? AND extended_hours=?",params).fetchone()
                row.update(dict(coverage))
                refresh = store.db.execute(
                    "SELECT last_attempt,last_success,status,error FROM price_history_refresh "
                    "WHERE instrument_id=? AND source=? AND frequency_type=? AND frequency=? AND extended_hours=?",
                    params).fetchone()
                if refresh is not None:
                    row.update(dict(refresh))
            rows.append(row)
    frame = pd.DataFrame(rows)
    for col in ("first","last"):
        frame[col] = pd.to_datetime(frame[col],unit="ms",utc=True)
    return frame
