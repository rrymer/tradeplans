"""Explicit issuer file adapters. No implicit network requests or rights assumptions."""
import csv
import json
from datetime import date, datetime
from io import BytesIO, StringIO
from pathlib import Path
from urllib.parse import urlsplit, urljoin
import math
import re
import pandas as pd
from tradeplans.analytics.symbols import download, SourceError
from tradeplans.analytics.catalogs import cache_path, publish, url_filename

ISSUERS = {"spdr": "State Street", "ishares": "iShares", "direxion": "Direxion"}
CATALOG_PAGES = {
    "spdr": "https://www.ssga.com/us/en/individual/resources/doc-viewer",
    "ishares": "https://www.ishares.com/us/products/etf-investments",
    "direxion": "https://www.direxion.com/all-etfs",
}
CATALOG_URLS = {
    "spdr": "https://www.ssga.com/library-content/products/fund-data/etfs/us/spdr-product-data-us-en.xlsx",
    "ishares": (
        "https://www.ishares.com/us/product-screener/product-screener-v3.1.jsn"
        "?dcrPath=/templatedata/config/product-screener-v3/data/en/us-ishares/"
        "ishares-product-screener-backend-config&siteEntryPassthrough=true"
    ),
    "direxion": CATALOG_PAGES["direxion"],
}
IVV_URL = "https://www.ishares.com/us/products/239726/ishares-core-s-p-500-etf/latest-holdings.csv"


def _source(provider):
    if provider not in ISSUERS:
        raise SourceError(f"Unknown ETF provider: {provider}")
    return ISSUERS[provider]


def _bytes(provider, file=None, url=None, *, authorized=False, fetch=download,
           refresh=False, offline=False):
    source = _source(provider)
    if (file is None) == (url is None):
        raise SourceError("Supply exactly one local file or explicit download URL")
    if file is not None:
        return Path(file).read_bytes(), None
    if refresh and offline:
        raise SourceError("Refresh and offline are mutually exclusive")
    path = cache_path(provider, url_filename(url))
    if path.is_file() and not refresh:
        return path.read_bytes(), None
    if offline:
        raise SourceError(f"Offline catalog miss: {provider}")
    if not authorized:
        raise SourceError("Remote retrieval requires confirmation of provider permission")
    return fetch(source, url).content, path


def _rows(content):
    return list(csv.reader(StringIO(content.decode("utf-8-sig")), strict=True))


def _date(value):
    for fmt in ("%Y-%m-%d", "%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%d-%b-%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(str(value).strip(), fmt).date().isoformat()
        except ValueError:
            pass
    raise SourceError(f"Unrecognized holdings date: {value!r}")


def _percent(value):
    text = str(value).strip()
    # A standalone dash denotes an unavailable reported weight, not zero.
    if text in {"-", "—", "–", ""}:
        return None
    try:
        result = float(text.rstrip("%").replace(",", "")) / 100
    except ValueError as exc:
        raise SourceError(f"Invalid percentage: {value!r}") from exc
    if not math.isfinite(result):
        raise SourceError("Non-finite weight")
    return result


def _table(rows, *, symbol_column, weight_column=None, name_column=None,
           asset_class_column=None, allow_duplicate_metadata=False):
    required = {v for v in (symbol_column, weight_column, name_column,
                            asset_class_column) if v is not None}
    for index, row in enumerate(rows):
        header = [str(v).strip() for v in row]
        if required.issubset(header):
            ambiguous = sorted(v for v in required if header.count(v) > 1)
            if ambiguous:
                raise SourceError(f"Duplicate required columns: {ambiguous}")
            if allow_duplicate_metadata:
                # Preserve every column, including repeated metrics and unnamed
                # Excel spacer cells, without overwriting any source values.
                reserved = set(header)
                used = set()
                for i, value in enumerate(header):
                    if not value or value in used:
                        base = value or f"unnamed_{i + 1}"
                        candidate = base
                        suffix = 2
                        while candidate in reserved or candidate in used:
                            candidate = f"{base}.{suffix}"
                            suffix += 1
                        header[i] = candidate
                    used.add(header[i])
            elif len(header) != len(set(header)):
                raise SourceError("Duplicate header")
            records = []
            for record in rows[index + 1:]:
                if not record or not any(str(v).strip() for v in record):
                    break
                if len(record) != len(header):
                    raise SourceError("Incomplete issuer record")
                records.append(dict(zip(header, record)))
            if not records:
                raise SourceError("No issuer records")
            return pd.DataFrame(records), rows[:index]
    raise SourceError(f"Missing issuer columns: {sorted(required)}")


def _read(content, *, sheet=0):
    if content.startswith(b"PK"):
        try:
            frame = pd.read_excel(BytesIO(content), sheet_name=sheet, header=None,
                                  dtype=str, keep_default_na=False)
        except ImportError as exc:
            raise SourceError("XLSX requires openpyxl: uv run --with openpyxl") from exc
        return frame.values.tolist()
    return _rows(content)


def ishares_holdings_url(product):
    """Resolve a US product URL, checking its portfolio ID against the catalog."""
    ident = str(product.get("provider_product_id", ""))
    if not ident.isdigit():
        raise SourceError("Missing iShares product ID")
    page = product.get("productPageUrl")
    if isinstance(page, str) and page.strip():
        parsed = urlsplit(urljoin("https://www.ishares.com", page))
        match = re.fullmatch(r"/us/products/(\d+)(?:/[^/]+)?/?", parsed.path)
        if (parsed.scheme != "https" or parsed.netloc != "www.ishares.com"
                or not match or match.group(1) != ident):
            raise SourceError("Unexpected iShares product page URL")
        return f"https://www.ishares.com{parsed.path.rstrip('/')}/latest-holdings.csv"
    return f"https://www.ishares.com/us/products/{ident}/fund/latest-holdings.csv"


def fetch_holdings(symbol, *, provider, file=None, url=None, authorized=False,
                   as_of=None, symbol_column=None, weight_column=None,
                   asset_class_column=None, sheet=0, fetch=download, refresh=False, offline=False):
    """Return reported rows, preserving original columns and signed weights.

    iShares CSV format is verified. For other issuers specify actual header
    names after inspecting the export. Dates must be explicit or in metadata.
    No inference from fund name, no exposure look-through.
    """
    source = _source(provider)
    symbol = symbol.strip().upper()
    if not symbol:
        raise SourceError("Fund symbol required")
    if file is None and url is None:
        if provider == "ishares" and symbol == "IVV":
            url = IVV_URL
        elif provider == "ishares":
            catalog = fetch_catalog(provider="ishares", authorized=authorized, offline=offline)
            matches = catalog[catalog["symbol"].eq(symbol)]
            if len(matches) != 1:
                raise SourceError(f"iShares fund not in catalog: {symbol}")
            url = ishares_holdings_url(matches.iloc[0].to_dict())
        elif provider == "spdr":
            if not re.fullmatch(r"[A-Z0-9]+", symbol):
                raise SourceError("Unsupported SPDR fund ticker")
            url = ("https://www.ssga.com/us/en/institutional/library-content/"
                   f"products/fund-data/etfs/us/holdings-daily-us-en-{symbol.lower()}.xlsx")
    content, destination = _bytes(provider, file, url, authorized=authorized, fetch=fetch,
                                  refresh=refresh, offline=offline)
    rows = _read(content, sheet=sheet)
    if provider == "spdr":
        symbol_column = symbol_column or "Ticker"
        weight_column = weight_column or "Weight"
    if provider == "ishares":
        symbol_column = symbol_column or "Ticker"
        if weight_column is None:
            weight_column = ("Market Weight" if any("Market Weight" in r for r in rows)
                             else "Weight (%)")
        asset_class_column = asset_class_column or "Asset Class"
    if not symbol_column or not weight_column:
        raise SourceError("Specify actual issuer symbol and percentage weight columns")
    frame, preamble = _table(rows, symbol_column=symbol_column, weight_column=weight_column,
                             asset_class_column=asset_class_column)
    stamps = [_date(row[1]) for row in preamble if len(row) > 1
              and str(row[0]).strip().lower() == "fund holdings as of"]
    if provider == "spdr":
        tickers = [str(row[1]).strip().upper() for row in preamble
                   if len(row) > 1 and str(row[0]).strip() == "Ticker Symbol:"]
        if tickers and tickers != [symbol]:
            raise SourceError("SPDR holdings ticker mismatch")
        if url is not None and not tickers:
            raise SourceError("Missing SPDR holdings fund ticker")
        for row in preamble:
            if len(row) > 1 and str(row[0]).strip() == "Holdings:":
                value = str(row[1]).strip()
                if not value.startswith("As of "):
                    raise SourceError("Invalid SPDR holdings date")
                stamps.append(_date(value[6:]))
    if as_of is None and not stamps:
        raise SourceError("Supply the report as_of date; download time is not report time")
    stamp = _date(as_of) if as_of is not None else stamps[0]
    if any(value != stamp for value in stamps):
        raise SourceError("Report date mismatch")
    frame["provider_symbol"] = frame[symbol_column].astype(str).str.strip()
    frame["weight"] = frame[weight_column].map(_percent).astype("Float64")
    frame["asset_class"] = (frame[asset_class_column] if asset_class_column
                            else None)
    frame["fund_symbol"] = symbol
    if provider == "spdr" and "Name" in frame:
        frame["name"] = frame["Name"]
    frame["source"] = source
    frame["as_of"] = stamp
    if destination is not None:
        publish(destination, content)
    return frame


def _spdr_catalog_rows(rows):
    """Flatten the two-level header in the US SPDR product workbook."""
    for i, row in enumerate(rows):
        header = [str(value).strip() for value in row]
        if not {"As of**", "Ticker", "Name"}.issubset(header):
            continue
        if i + 1 >= len(rows):
            raise SourceError("Missing SPDR product rows")
        sub = [str(value).strip() for value in rows[i + 1]]
        if (len(sub) == len(header) and not sub[header.index("Ticker")]
                and not sub[header.index("Name")]
                and any(value in {"1 Month", "QTD", "YTD", "1 Year"} for value in sub)):
            group = None
            for j, value in enumerate(header):
                if value:
                    group = value if value.startswith("Total Returns (") else None
                if sub[j]:
                    header[j] = f"{group} / {sub[j]}" if group else (
                        f"{value} / {sub[j]}" if value else sub[j])
            return rows[:i] + [header] + rows[i + 2:]
        return rows
    return rows


def _ishares_value(value):
    if isinstance(value, dict):
        value = value.get("d", value.get("r"))
    if isinstance(value, str):
        value = value.strip()
        if value in {"", "-"}:
            return None
    return value


def _ishares_catalog(content, *, as_of=None):
    """Decode the US screener, retaining the source's individual metric dates."""
    try:
        payload = json.loads(content)
    except (ValueError, UnicodeError) as exc:
        raise SourceError("Invalid iShares catalog JSON") from exc
    if not isinstance(payload, dict):
        raise SourceError("Expected iShares catalog object keyed by portfolio ID")
    records = []
    for key, product in payload.items():
        if not isinstance(product, dict) or product.get("productType") != "ISHARES_FUND_DATA":
            continue
        views = product.get("productView")
        if not isinstance(views, list):
            raise SourceError("Missing iShares product view")
        if "etf" not in [str(view).lower() for view in views]:
            continue
        ticker = _ishares_value(product.get("localExchangeTicker"))
        name = _ishares_value(product.get("fundName"))
        identifier = product.get("portfolioId", key)
        if isinstance(identifier, dict):
            identifier = identifier.get("r", identifier.get("d"))
        if not isinstance(ticker, str) or not isinstance(name, str):
            raise SourceError("Missing iShares fund identity")
        if not str(identifier).isdigit():
            raise SourceError("Invalid iShares portfolio ID")
        row = {field: _ishares_value(value) for field, value in product.items()}
        for field, value in product.items():
            if isinstance(value, dict) and "r" in value:
                row[field + "_raw"] = value["r"]
        row.update(symbol=ticker.upper(), provider_symbol=ticker, name=name,
                   provider_product_id=str(identifier), source="iShares")
        # Screener is a collection of metrics with separate dates, not one
        # report dated by NAV. Never fabricate a unified report date.
        row["as_of"] = None
        records.append(row)
    if not records:
        raise SourceError("No iShares ETF records in catalog")
    frame = pd.DataFrame(records)
    if frame.symbol.duplicated().any() or frame.provider_product_id.duplicated().any():
        raise SourceError("Duplicate iShares fund identity")
    if as_of is not None:
        raise SourceError("iShares screener has no unified report date; omit as_of")
    return frame


def fetch_catalog(*, provider, file=None, url=None, authorized=False, as_of=None,
                  symbol_column="Ticker", name_column=None, sheet=0, fetch=download,
                  refresh=False, offline=False):
    """Parse an issuer export with explicit column mapping and report date.

    Default SPDR URL is a workbook, iShares is a JSON screener.\n    Direxion HTML adapter is not yet supported.
    """
    _source(provider)
    if file is None and url is None:
        url = CATALOG_URLS[provider]
        if provider == "direxion":
            raise SourceError(f"{provider} catalog URL: {url}; HTML adapter not implemented")
    if name_column is None:
        name_column = "Name"
    content, destination = _bytes(provider, file, url, authorized=authorized, fetch=fetch,
                                  refresh=refresh, offline=offline)
    if provider == "ishares" and (content.lstrip().startswith(b"{") or url == CATALOG_URLS["ishares"]):
        frame = _ishares_catalog(content, as_of=as_of)
        if destination is not None:
            publish(destination, content)
        return frame
    rows = _read(content, sheet=sheet)
    if provider == "spdr":
        rows = _spdr_catalog_rows(rows)
    frame, _ = _table(rows, symbol_column=symbol_column,
                      name_column=name_column, allow_duplicate_metadata=True)
    frame["provider_symbol"] = frame[symbol_column].astype(str).str.strip()
    frame["symbol"] = frame["provider_symbol"].str.upper()
    if provider == "spdr":
        frame["symbol"] = frame["symbol"].str.rstrip("®™").str.strip()
    frame["name"] = frame[name_column].astype(str).str.strip()
    if (frame["symbol"].eq("").any() or frame["name"].eq("").any()
            or frame["symbol"].duplicated().any()):
        raise SourceError("Missing or duplicate fund identity")
    frame["source"] = _source(provider)
    if provider == "spdr" and "As of**" in frame:
        frame["as_of"] = frame["As of**"].map(_date)
        # Report dates come from the actual file, not the download date.
        # An explicit date is an assertion, not a historical-download selector.
        if as_of is not None and not frame["as_of"].eq(_date(as_of)).all():
            raise SourceError("Catalog report date differs from requested as_of; omit as_of for latest")
    elif as_of is not None:
        frame["as_of"] = _date(as_of)
    else:
        raise SourceError("No catalog report date; specify as_of")
    if destination is not None:
        publish(destination, content)
    return frame
