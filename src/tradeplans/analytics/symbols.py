"""Read-only security symbol directory and reference-data helpers."""
from dataclasses import asdict, dataclass, fields
import csv
from datetime import date, datetime, timezone
from io import StringIO
from zoneinfo import ZoneInfo
from typing import Callable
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
        rows = list(csv.reader(StringIO(document.content.decode("utf-8-sig")),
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
