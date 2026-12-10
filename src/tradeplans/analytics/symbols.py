"""Read-only security symbol directory and reference-data helpers."""
from dataclasses import asdict, dataclass, fields
import builtins
import csv
import json
from datetime import date, datetime, timezone
from io import StringIO
from zoneinfo import ZoneInfo
from typing import Callable
from threading import RLock
import pandas as pd
import requests


class SourceError(RuntimeError):
    """A reference source could not provide a usable response."""


@dataclass(frozen=True)
class Download:
    source: str
    url: str
    retrieved_at: datetime
    content: bytes


def download(source: str, url: str, *, params=None,
             get: Callable = requests.get, timeout: float = 30,
             max_bytes: int = 32 * 1024 * 1024) -> Download:
    """Fetch bounded data without credentials, retries or implicit persistence."""
    if not url.startswith("https://") or timeout <= 0 or max_bytes <= 0:
        raise ValueError("HTTPS, positive timeout and size limit required")
    try:
        with get(url, params=params, timeout=timeout, stream=True) as response:
            response.raise_for_status()
            if not response.url.startswith("https://"):
                raise SourceError(f"{source}: insecure redirect")
            if "html" in response.headers.get("Content-Type", "").lower():
                raise SourceError(f"{source}: unexpected HTML response")
            content = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                content.extend(chunk)
                if len(content) > max_bytes:
                    raise SourceError(f"{source}: download exceeds size limit")
            if not content or not content.strip():
                raise SourceError(f"{source}: empty download")
            if content.lstrip().lower().startswith((b"<!doctype html", b"<html")):
                raise SourceError(f"{source}: unexpected HTML response")
            return Download(source, response.url, datetime.now(timezone.utc), bytes(content))
    except requests.RequestException as exc:
        raise SourceError(f"{source}: download failed") from exc


# Nasdaq Trader symbol directories
BASE_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/"
FILES = ("nasdaqlisted.txt", "otherlisted.txt")


@dataclass(frozen=True)
class Listing:
    symbol: str
    name: str
    exchange: str
    etf: bool
    provider_symbol: str
    alternate_symbol: str | None = None


@dataclass(frozen=True)
class Directory:
    download: Download
    as_of: datetime
    listings: tuple[Listing, ...]

    def to_dataframe(self) -> pd.DataFrame:
        """Return a fresh table of listings with row-level source provenance."""
        frame = pd.DataFrame.from_records(
            (asdict(item) for item in self.listings),
            columns=[field.name for field in fields(Listing)],
        )
        frame["etf"] = frame["etf"].astype(bool)
        frame["source"] = self.download.source
        frame["as_of"] = self.as_of
        return frame


def parse_directory(document: Download, filename: str) -> Directory:
    """Require the documented header, complete records and timestamp footer."""
    if filename not in FILES:
        raise ValueError("Unknown Nasdaq directory")
    nasdaq = filename == FILES[0]
    symbol_field = "Symbol" if nasdaq else "ACT Symbol"
    required = {symbol_field, "Security Name", "ETF", "Test Issue",
                "Market Category" if nasdaq else "Exchange"}
    if not nasdaq:
        required |= {"NASDAQ Symbol", "CQS Symbol"}
    try:
        rows = builtins.list(csv.reader(StringIO(document.content.decode("utf-8-sig")),
                               delimiter="|", strict=True))
        header, *body, footer = rows
        if not required.issubset(header) or len(header) != len(set(header)):
            raise ValueError("invalid header")
        # Nasdaq metadata trailers need not have the same width as data rows.
        if not footer or any(field.strip() for field in footer[1:]):
            raise ValueError("invalid footer")
        prefix = "File Creation Time: "
        if not footer[0].startswith(prefix):
            raise ValueError("missing timestamp footer")
        stamp = footer[0][len(prefix):].strip()
        if stamp.startswith(prefix):
            stamp = stamp[len(prefix):].strip()
        as_of = datetime.strptime(stamp, "%m%d%Y%H:%M").replace(
            tzinfo=ZoneInfo("America/New_York"))
        listings = []
        seen = set()
        for row in body:
            if len(row) != len(header):
                raise ValueError("incomplete record")
            item = dict(zip(header, row))
            if item["Test Issue"] not in {"Y", "N"} or item["ETF"] not in {"Y", "N"}:
                raise ValueError("invalid flags")
            if item["Test Issue"] == "Y":
                continue
            symbol = item[symbol_field].strip()
            name = item["Security Name"].strip()
            exchange = "NASDAQ" if nasdaq else item["Exchange"].strip()
            if not symbol or not name or not exchange or symbol in seen:
                raise ValueError("missing or duplicate listing")
            seen.add(symbol)
            listings.append(Listing(symbol, name, exchange, item["ETF"] == "Y",
                                    symbol, None if nasdaq else item["NASDAQ Symbol"]))
        if not listings:
            raise ValueError("no non-test listings")
        return Directory(document, as_of, tuple(listings))
    except (ValueError, UnicodeError, csv.Error, IndexError) as exc:
        raise SourceError(f"Nasdaq Trader {filename}: invalid directory ({exc})") from exc


def fetch_directories(*, fetch=download, refresh=False, offline=False,
                      cache=True) -> tuple[Directory, Directory]:
    """Cache-first retrieval; validate both files before publishing downloads."""
    from tradeplans.analytics.catalogs import cache_path, publish
    from datetime import datetime, timezone
    if refresh and offline:
        raise SourceError("Refresh and offline are mutually exclusive")
    # Injected transports remain isolated unless the caller opts in explicitly
    # via the real transport; test fixtures must never pollute the local cache.
    use_cache = cache and fetch is download
    directories = []
    pending = []
    for name in FILES:
        path = cache_path("nasdaq", name)
        if use_cache and path.is_file() and not refresh:
            document = Download("Nasdaq Trader", BASE_URL + name,
                datetime.fromtimestamp(path.stat().st_mtime, timezone.utc), path.read_bytes())
        else:
            if offline:
                raise SourceError(f"Offline catalog miss: {name}")
            document = fetch("Nasdaq Trader", BASE_URL + name)
            if use_cache:
                pending.append((path, document.content))
        directories.append(parse_directory(document, name))
    for path, content in pending:
        publish(path, content)
    return tuple(directories)


def fetch_listings(*, fetch=download, refresh=False, offline=False, cache=True) -> pd.DataFrame:
    """Fetch both US listing directories and return one table; preserve source codes."""
    directories = fetch_directories(fetch=fetch, refresh=refresh, offline=offline, cache=cache)
    return pd.concat([directory.to_dataframe() for directory in directories],
                     ignore_index=True)


# OCC listed products
URL = "https://marketdata.theocc.com/daily-delo-download"


def fetch_listed_products(report_date: date, *, fetch=download) -> Download:
    """Request a specific report date; never substitute another trading day."""
    if type(report_date) is not date:
        raise ValueError("A report date is required")
    return fetch("OCC", URL, params={"reportDate": report_date.strftime("%Y%m%d"),
                                     "format": "xml"})


# Nasdaq stock screener (company classifications, not ETF investment focus).
SCREENER_URL = "https://api.nasdaq.com/api/screener/stocks"
SCREENER_SOURCE = "Nasdaq Stock Screener"
SCREENER_TAXONOMY = "nasdaq-screener"


def parse_screener(document):
    """Validate an untruncated response and retain source fields unchanged."""
    try:
        payload = json.loads(document.content)
        # The download projection may return a bare array instead of the
        # display endpoint's paginated envelope.
        if isinstance(payload, builtins.list):
            rows = payload
            total = len(rows)
            has_reported_total = False
        else:
            data = payload["data"]
            if isinstance(data, builtins.list):
                rows = data
                reported = payload.get("totalrecords")
            elif isinstance(data, dict):
                # Nasdaq download responses may expose rows directly or
                # under the display table. Require an explicit row array.
                table = data.get("table")
                if isinstance(table, dict) and "rows" in table:
                    rows = table["rows"]
                elif "rows" in data:
                    rows = data["rows"]
                else:
                    raise ValueError(f"Unrecognized screener data fields: {sorted(data)}")
                reported = data.get("totalrecords", payload.get("totalrecords"))
            else:
                raise ValueError("Invalid screener data envelope")
            has_reported_total = reported is not None
            total = int(reported) if has_reported_total else len(rows)
        if not isinstance(rows, builtins.list) or not rows or len(rows) != total:
            raise ValueError("empty or incomplete screener response")
        if any(not isinstance(row, dict) or not {"symbol", "name"}.issubset(row)
               for row in rows):
            raise ValueError("missing screener identity fields")
        frame = pd.DataFrame(rows)
        if not {"sector", "industry"}.issubset(frame.columns):
            raise ValueError("missing sector/industry fields; request download=true")
        if any(not isinstance(v, str) or not v.strip() for v in frame["name"]):
            raise ValueError("invalid name")
        frame.attrs["reported_total"] = total if has_reported_total else None
        if any(not isinstance(v, str) or not v.strip() for v in frame["symbol"]):
            raise ValueError("invalid ticker")
        frame["symbol"] = frame["symbol"].str.strip().str.upper()
        if frame.symbol.duplicated().any():
            raise ValueError("duplicate ticker")
        for field in ("sector", "industry"):
            frame[field] = frame[field].map(
                lambda v: v.strip() if isinstance(v, str) and v.strip() not in {"", "-", "N/A"} else None)
        frame["source"] = SCREENER_SOURCE
        frame["taxonomy"] = SCREENER_TAXONOMY
        frame["retrieved_at"] = document.retrieved_at
        # The response has no established classification effective date.
        frame["as_of"] = None
        return frame
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise SourceError(f"Invalid Nasdaq screener response: {exc}") from exc


def fetch_screener(*, exchange=None, authorized=False, refresh=False,
                   offline=False, fetch=download):
    """Fetch all rows for the selected exchange, or all exchanges by default."""
    from tradeplans.analytics.catalogs import cache_path, publish
    if exchange is not None:
        if not isinstance(exchange, str) or exchange.lower() not in {"nasdaq", "nyse", "amex"}:
            raise ValueError("exchange must be nasdaq, nyse, amex or None")
        exchange = exchange.lower()
    if refresh and (offline or not authorized):
        raise ValueError("Refresh requires authorized online retrieval")
    cache = cache_path("nasdaq", f"screener-{exchange or 'all'}.json")
    if cache.is_file() and not refresh:
        return parse_screener(Download(SCREENER_SOURCE, SCREENER_URL,
            datetime.fromtimestamp(cache.stat().st_mtime, timezone.utc), cache.read_bytes()))
    if offline or not authorized:
        raise SourceError("No cached Nasdaq screener; authorize retrieval first")
    params = {"tableonly": "true", "limit": 10000, "download": "true"}
    if exchange:
        params["exchange"] = exchange
    document = fetch(SCREENER_SOURCE, SCREENER_URL, params=params)
    frame = parse_screener(document)
    publish(cache, document.content)
    return frame


def fetch_classifications(**kwargs):
    """Company classification projection with explicit source provenance."""
    return fetch_screener(**kwargs)[["symbol", "name", "sector", "industry",
                                     "taxonomy", "source", "as_of", "retrieved_at"]].copy()


# A single enriched table per environment. Serialize initial loads/refreshes
# so concurrent strategy workers cannot publish a half-built universe.
_UNIVERSES = {}
_UNIVERSE_LOCK = RLock()


def _numeric_column(series, *, currency=False, percent=False):
    """Normalize screener display values; unknown or malformed values stay null."""
    text = series.astype("string").str.strip().str.replace(",", "", regex=False)
    if currency:
        text = text.str.replace("$", "", regex=False)
    if percent:
        text = text.str.removesuffix("%")
    return pd.to_numeric(text, errors="coerce").replace(
        [float("inf"), -float("inf")], float("nan")).astype("Float64")


def _build_universe(listings, screener):
    master = listings.rename(columns={"source": "listing_source", "as_of": "listing_as_of"}).copy()
    if master.symbol.duplicated().any():
        raise SourceError("Ambiguous symbol in listing directories")
    data = screener.rename(columns={"name": "company_name",
                                   "source": "classification_source",
                                   "as_of": "classification_as_of",
                                   "taxonomy": "classification_taxonomy",
                                   "retrieved_at": "classification_retrieved_at"}).copy()
    data["screener_match"] = True
    # Do not assign company classifications to funds merely by ticker.
    data = data[data.symbol.isin(master.loc[~master.etf, "symbol"])]
    frame = master.merge(data, on="symbol", how="left", validate="one_to_one")
    frame["screener_match"] = frame["screener_match"].eq(True)
    for target, source, currency, percent in (
        ("market_cap", "marketCap", True, False),
        ("last_price", "lastsale", True, False),
        ("price_change", "netchange", True, False),
        ("percent_change", "pctchange", False, True),
        ("volume", "volume", False, False),
        ("ipo_year", "ipoyear", False, False),
    ):
        if source in frame:
            frame[target] = _numeric_column(frame[source], currency=currency, percent=percent)
        else:
            frame[target] = pd.Series(pd.NA, index=frame.index, dtype="Float64")
    frame = frame.sort_values("symbol").reset_index(drop=True)
    frame.attrs["screener_reported_total"] = screener.attrs.get("reported_total")
    frame.attrs["screener_rows"] = len(screener)
    frame.attrs["matched_rows"] = int(frame["screener_match"].sum())
    frame.attrs["listing_rows"] = len(master)
    return frame


def universe(*, authorized=False, refresh=False, offline=False):
    """Return a copy of the cached full listed universe, enriched by the screener.

    First use reads validated disk files or retrieves missing files when
    authorized. Refresh reloads both sources; a failure retains the last
    good in-process table. No SQLite access or broker calls.
    """
    from tradeplans.analytics.catalogs import catalog_dir
    if refresh and (offline or not authorized):
        raise ValueError("Refresh requires authorized online retrieval")
    key = catalog_dir().resolve()
    offline = offline or not authorized
    with _UNIVERSE_LOCK:
        if refresh or key not in _UNIVERSES:
            screener = fetch_screener(authorized=authorized, refresh=refresh, offline=offline)
            listings = fetch_listings(refresh=refresh, offline=offline)
            _UNIVERSES[key] = _build_universe(listings, screener)
        return _UNIVERSES[key].copy(deep=True)


def import_screener(file):
    """Validate a manually downloaded all-exchange JSON file and rebuild memory.

    No network requests. Existing disk and memory caches are retained if the
    file or the join fails. Bare arrays have no independent record count.
    """
    from pathlib import Path
    from tradeplans.analytics.catalogs import cache_path, catalog_dir, publish
    source = Path(file).expanduser()
    with _UNIVERSE_LOCK:
        content = source.read_bytes()
        stamp = datetime.fromtimestamp(source.stat().st_mtime, timezone.utc)
        screener = parse_screener(Download(SCREENER_SOURCE, SCREENER_URL, stamp, content))
        frame = _build_universe(fetch_listings(offline=True), screener)
        destination = cache_path("nasdaq", "screener-all.json")
        publish(destination, content)
        # Keep the source file's timestamp consistent with subsequent reads.
        import os
        os.utime(destination, (stamp.timestamp(), stamp.timestamp()))
        _UNIVERSES[catalog_dir().resolve()] = frame
        return frame.copy(deep=True)


def clear_universe_cache():
    """Discard parsed in-process tables without deleting disk files."""
    with _UNIVERSE_LOCK:
        _UNIVERSES.clear()


def refresh_classifications(*, path=None, authorized=False, refresh=False, offline=False):
    """Explicitly persist matched company classifications from the working universe."""
    from tradeplans.store.watchlists import WatchlistStore
    frame = universe(authorized=authorized, refresh=refresh, offline=offline)
    matched = frame.loc[frame.screener_match].copy()
    with WatchlistStore(path) as store, store.db:
        store.db.execute("BEGIN IMMEDIATE")
        for row in matched.to_dict("records"):
            ident = store._instrument(row["symbol"], "EQUITY", name=row["name"])
            store.db.execute(
                "INSERT INTO instrument_classifications "
                "(instrument_id,taxonomy,source,sector,industry,as_of) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(instrument_id,taxonomy,source) DO UPDATE SET "
                "sector=excluded.sector,industry=excluded.industry,as_of=excluded.as_of",
                (ident, SCREENER_TAXONOMY, SCREENER_SOURCE,
                 None if pd.isna(row["sector"]) else row["sector"],
                 None if pd.isna(row["industry"]) else row["industry"], None))
    return matched


def list(*, sector=None, industry=None, etf=None, exchange=None,
         authorized=False, offline=False, refresh=False, path=None):
    """Filter the process-local universe. The legacy path argument is unused."""
    filters = []
    for field, value in (("sector", sector), ("industry", industry), ("exchange", exchange)):
        if value is not None:
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field} must be a nonempty string")
            filters.append((field, value.strip().casefold()))
    if etf is not None and type(etf) is not bool:
        raise ValueError("etf must be a boolean")
    frame = universe(authorized=authorized, offline=offline, refresh=refresh)
    for field, value in filters:
        if field == "exchange":
            value = {"nyse": "n", "amex": "a", "nyse american": "a",
                     "nyse arca": "p", "cboe bzx": "z", "iex": "v"}.get(value, value)
        frame = frame.loc[frame[field].astype("string").str.casefold().eq(value).fillna(False)]
    if etf is not None:
        frame = frame.loc[frame.etf.eq(etf)]
    return frame.reset_index(drop=True)


def search(query, *, authorized=False, offline=False):
    """Case-insensitive literal symbol/name discovery, including listed ETFs."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query must be a nonempty string")
    frame = universe(authorized=authorized, offline=offline)
    query = query.strip()
    mask = (frame.symbol.str.contains(query, case=False, regex=False, na=False)
            | frame.name.str.contains(query, case=False, regex=False, na=False)
            | frame.company_name.str.contains(query, case=False, regex=False, na=False))
    return frame.loc[mask].reset_index(drop=True)
