"""Nasdaq Trader listed-security directory, preserving provider identifiers."""
import csv
from dataclasses import dataclass
from datetime import datetime
from io import StringIO
from zoneinfo import ZoneInfo

from .sources import Download, SourceError, download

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
        if len(footer) != len(header) or any(footer[1:]):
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


def fetch_directories(*, fetch=download) -> tuple[Directory, Directory]:
    """Return both listing files or raise; no partial result is published."""
    return tuple(parse_directory(fetch("Nasdaq Trader", BASE_URL + name), name)
                 for name in FILES)
