"""Offline ETF catalog backed by the shared security master and watchlists.

Only caller-supplied reference data is persisted. No provider coverage is implied.
"""
from datetime import date
import math
import time
import pandas as pd

from tradeplans.analytics.etf_sources import fetch_catalog, fetch_holdings, ishares_holdings_url
from tradeplans.analytics.symbols import SourceError
from tradeplans.store.watchlists import WatchlistStore, _required


class ETFError(ValueError):
    """Missing coverage or invalid ETF reference data."""


def _fraction(value):
    if value is not None and (type(value) not in (int, float)
                              or not math.isfinite(value) or not 0 <= value <= 1):
        raise ETFError("Expected a finite fraction between zero and one")
    return value


class ETFStore(WatchlistStore):
    def register(self, symbol, *, source, as_of, name=None, issuer=None,
                 expense_ratio=None, exchange=None):
        source = _required(source, "Source")
        as_of = date.fromisoformat(as_of).isoformat()
        expense_ratio = _fraction(expense_ratio)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            ident = self._instrument(symbol, "EQUITY", exchange, name)
            self.db.execute(
                "INSERT INTO etf_catalog(instrument_id,source,as_of,issuer,expense_ratio) "
                "VALUES (?,?,?,?,?) ON CONFLICT(instrument_id) DO UPDATE SET "
                "source=excluded.source,as_of=excluded.as_of,issuer=excluded.issuer,"
                "expense_ratio=excluded.expense_ratio",
                (ident, source, as_of, issuer, expense_ratio))
            return ident

    def _fund(self, symbol):
        row = self.db.execute(
            "SELECT i.symbol,i.name,i.exchange,e.* FROM etf_catalog e JOIN instruments i "
            "ON i.id=e.instrument_id WHERE i.symbol=?",
            (_required(symbol, "Symbol").upper(),)).fetchone()
        if row is None:
            raise ETFError(f"ETF not covered: {symbol}")
        return dict(row)

    def set_focus(self, symbol, *, taxonomy, source, sector, as_of, industry=""):
        taxonomy, source, sector = (_required(v, k) for v,k in
                                    ((taxonomy,"Taxonomy"),(source,"Source"),(sector,"Sector")))
        as_of = date.fromisoformat(as_of).isoformat()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            fund = self._fund(symbol)
            self.db.execute(
                "INSERT INTO etf_focus VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(instrument_id,taxonomy,source,sector,industry) "
                "DO UPDATE SET as_of=excluded.as_of",
                (fund["instrument_id"],taxonomy,source,sector,industry.strip(),as_of))

    def replace_holdings(self, symbol, members, *, source, as_of):
        """Atomically replace a caller-validated, nonempty holdings snapshot.

        Members are (equity symbol, fractional weight or None) pairs.
        Completeness and provider permissions must be validated by the caller.
        """
        source = _required(source, "Source")
        as_of = date.fromisoformat(as_of).isoformat()
        rows = [(_required(ticker, "Symbol").upper(), _fraction(weight))
                for ticker,weight in members]
        if not rows or len({s for s,w in rows}) != len(rows):
            raise ETFError("Empty or duplicate holdings snapshot")
        if sum(w for _,w in rows if w is not None) > 1.000001:
            raise ETFError("Holdings weights exceed one")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            fund = self._fund(symbol)
            list_id = fund["holdings_watchlist_id"]
            if list_id is None:
                cursor = self.db.execute(
                    "INSERT INTO watchlists(name,kind,source) VALUES (?,'system',?)",
                    (f'ETF:{fund["symbol"]}:holdings',source))
                list_id = cursor.lastrowid
                self.db.execute("UPDATE etf_catalog SET holdings_watchlist_id=? WHERE instrument_id=?",
                                (list_id,fund["instrument_id"]))
            self.db.execute("DELETE FROM watchlist_members WHERE watchlist_id=?", (list_id,))
            for ticker,weight in rows:
                ident = self._instrument(ticker,"EQUITY")
                self.db.execute("INSERT INTO watchlist_members(watchlist_id,instrument_id,weight) VALUES (?,?,?)",
                                (list_id,ident,weight))
            self.db.execute(
                "UPDATE watchlists SET source=?,as_of=?,last_successful_refresh=CURRENT_TIMESTAMP,"
                "last_refresh_attempt=CURRENT_TIMESTAMP,refresh_status='success',refresh_error=NULL WHERE id=?",
                (source,as_of,list_id))

    def industries(self):
        return pd.read_sql_query(
            "SELECT DISTINCT taxonomy,source,sector,industry FROM etf_focus ORDER BY taxonomy,sector,industry,source",
            self.db)

    def list(self, *, industry=None, sector=None, taxonomy=None):
        filters = []
        for field, value in (("industry", industry), ("sector", sector),
                             ("taxonomy", taxonomy)):
            if value is None:
                continue
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field} must be a nonempty string")
            filters.append((field, value.strip()))
        if filters:
            if not self.db.execute("SELECT 1 FROM etf_focus LIMIT 1").fetchone():
                raise ETFError("ETF focus catalog is unpopulated; import issuer classifications first")
            # Validate each dimension independently. A valid combination may
            # legitimately return no funds, which is not an exception.
            for field, value in filters:
                valid = [row[0] for row in self.db.execute(
                    f"SELECT DISTINCT {field} FROM etf_focus "
                    f"WHERE {field} IS NOT NULL AND TRIM({field}) != '' "
                    f"ORDER BY {field} COLLATE NOCASE")]
                if any(value.casefold() == item.casefold() for item in valid):
                    continue
                hint = ""
                if field in {"industry", "sector"}:
                    other = "sector" if field == "industry" else "industry"
                    match = self.db.execute(
                        f"SELECT {other} FROM etf_focus WHERE {other} = ? COLLATE NOCASE LIMIT 1",
                        (value,)).fetchone()
                    if match:
                        hint = f" Use {other}={match[0]!r} instead."
                options = ", ".join(valid) or "(none cached)"
                raise ValueError(f"Unknown {field}: {value!r}.{hint} Available {field} values: {options}")
        base = "SELECT i.symbol,i.name,i.exchange,e.source,e.as_of,e.issuer,e.expense_ratio FROM etf_catalog e JOIN instruments i ON i.id=e.instrument_id"
        if filters:
            where = " AND ".join(f"f.{k} = ? COLLATE NOCASE" for k,_ in filters)
            base += " WHERE EXISTS (SELECT 1 FROM etf_focus f WHERE f.instrument_id=e.instrument_id AND "+where+")"
        return pd.read_sql_query(base+" ORDER BY i.symbol",self.db,params=[v for _,v in filters])

    def get(self, symbol):
        fund = self._fund(symbol)
        fund["focus"] = [dict(row) for row in self.db.execute(
            "SELECT taxonomy,source,sector,industry,as_of FROM etf_focus WHERE instrument_id=? ORDER BY taxonomy,source,sector,industry",
            (fund["instrument_id"],))]
        list_id = fund["holdings_watchlist_id"]
        fund["cached_holdings_count"] = None if list_id is None else self.db.execute(
            "SELECT COUNT(*) FROM watchlist_members WHERE watchlist_id=?", (list_id,)).fetchone()[0]
        return fund

    def holdings(self, symbol, *, min_as_of=None):
        fund = self._fund(symbol)
        list_id = fund["holdings_watchlist_id"]
        result = pd.read_sql_query(
            "SELECT i.symbol,i.name,m.weight,w.source,w.as_of FROM watchlist_members m "
            "JOIN instruments i ON i.id=m.instrument_id JOIN watchlists w ON w.id=m.watchlist_id "
            "WHERE w.id=? ORDER BY i.symbol",self.db,params=[list_id])
        if result.empty:
            raise ETFError(f"No cached holdings for {symbol}; import a verified holdings snapshot first")
        if min_as_of is not None and result["as_of"].iloc[0] < date.fromisoformat(min_as_of).isoformat():
            raise ETFError(f"Stale cached holdings for {symbol}")
        return result

    def containing(self, symbol):
        result = pd.read_sql_query(
            "SELECT fund.symbol AS symbol,m.weight,w.source,w.as_of FROM etf_catalog e "
            "JOIN instruments fund ON fund.id=e.instrument_id JOIN watchlists w ON w.id=e.holdings_watchlist_id "
            "JOIN watchlist_members m ON m.watchlist_id=w.id JOIN instruments i ON i.id=m.instrument_id "
            "WHERE i.asset_type='EQUITY' AND i.symbol=? ORDER BY fund.symbol",
            self.db,params=[_required(symbol,"Symbol").upper()])
        result.attrs["covered_funds"] = self.db.execute(
            "SELECT COUNT(*) FROM etf_catalog WHERE holdings_watchlist_id IS NOT NULL").fetchone()[0]
        result.attrs["catalog_funds"] = self.db.execute("SELECT COUNT(*) FROM etf_catalog").fetchone()[0]
        return result


def industries(*, path=None):
    with ETFStore(path) as store:
        _bootstrap_catalog(store, path)
        return store.industries()


def list(*, industry=None, sector=None, taxonomy=None, path=None):
    with ETFStore(path) as store:
        _bootstrap_catalog(store, path)
        return store.list(industry=industry,sector=sector,taxonomy=taxonomy)


def get(symbol, *, path=None):
    with ETFStore(path) as store:
        _bootstrap_catalog(store, path)
        return store.get(symbol)


def _eligible_listings(*, offline):
    from tradeplans.analytics.symbols import fetch_listings
    listed = fetch_listings(offline=offline)
    return set(listed.loc[~listed["etf"], "symbol"])


def _load_issuer_holdings(store, symbol, *, authorized, offline, refresh,
                          min_as_of, eligible, product=None):
    fund = None
    try:
        fund = store.get(symbol)
    except ETFError:
        if product is None:
            raise
    provider = "ishares" if product is not None or (fund and fund["source"] == "iShares") else "spdr"
    if fund is not None and fund["source"] != ("iShares" if provider == "ishares" else "State Street"):
        raise ETFError(f"Conflicting issuer for {symbol}")
    options = {}
    if product is not None:
        options["url"] = ishares_holdings_url(product)
    frame = fetch_holdings(symbol, provider=provider, authorized=authorized,
                           offline=offline, refresh=refresh, **options)
    stamp = frame["as_of"].iloc[0]
    if min_as_of is not None and stamp < min_as_of:
        raise ETFError(f"Stale issuer holdings for {symbol}")
    if provider == "spdr":
        if "Local Currency" not in frame or "Identifier" not in frame:
            raise ETFError("Missing SPDR holdings identity fields")
        matched = frame[frame["provider_symbol"].isin(eligible)
                        & frame["Local Currency"].eq("USD")]
    else:
        # iShares reports explicit asset class. Require US security identity,
        # not just a matching ticker on an unrelated overseas exchange.
        if "ISIN" not in frame:
            raise ETFError("Missing iShares ISIN column")
        matched = frame[frame["provider_symbol"].isin(eligible)
                        & frame["asset_class"].astype(str).str.strip().str.casefold().eq("equity")
                        & frame["ISIN"].astype(str).str.startswith("US")]
    if matched.empty:
        raise ETFError("No matching US listed securities in holdings report")
    members = [(ticker, None if pd.isna(weight) else float(weight))
               for ticker, weight in zip(matched["provider_symbol"], matched["weight"])]
    # Keep the last good snapshot if a provider serves an older file.
    if fund is None:
        # Catalog has no common report date. Register the fund identity only
        # once a dated issuer holdings report has been obtained.
        store.register(symbol, source="iShares", issuer="iShares",
                       name=product["name"], as_of=stamp)
        fund = store.get(symbol)
    prior = store.db.execute("SELECT as_of FROM watchlists WHERE id=?",
                             (fund["holdings_watchlist_id"],)).fetchone()
    if prior is not None and prior["as_of"] and prior["as_of"] > stamp:
        raise ETFError(f"Issuer holdings older than cached snapshot for {symbol}")
    store.replace_holdings(symbol, members, source=("iShares (US listed equity projection)" if provider == "ishares" else "State Street (US listed security projection)"),
                           as_of=stamp)
    result = store.holdings(symbol, min_as_of=min_as_of)
    result.attrs["excluded_rows"] = len(frame) - len(matched)
    return result


def holdings(symbol, *, min_as_of=None, path=None, authorized=False,
             offline=False, refresh=False):
    """Read cached membership, or retrieve a supported issuer snapshot on miss."""
    if refresh and (offline or not authorized):
        raise ValueError("Refresh requires authorized online retrieval")
    offline = offline or not authorized
    if min_as_of is not None:
        min_as_of = date.fromisoformat(min_as_of).isoformat()
    with ETFStore(path) as store:
        _bootstrap_catalog(store, path)
        if not refresh:
            try:
                return store.holdings(symbol, min_as_of=min_as_of)
            except ETFError:
                pass
        try:
            return _load_issuer_holdings(store, symbol, authorized=authorized,
                offline=offline, refresh=refresh or (min_as_of is not None and not offline),
                min_as_of=min_as_of, eligible=_eligible_listings(offline=offline))
        except SourceError as exc:
            raise ETFError(f"Cannot load holdings for {symbol}: {exc}") from exc


def refresh_all_holdings(*, provider="spdr", authorized=False, offline=False,
                         refresh=False, min_as_of=None, symbols=None, path=None,
                         delay=1.0, progress=None):
    """Load registered funds sequentially; return a per-fund outcome DataFrame.

    A failed fund does not discard previous successful imports or snapshots.
    Network retrieval is opt-in. Reverse membership remains a local query.
    progress, if supplied, receives a copy of each completed outcome dict.
    """
    from zipfile import BadZipFile
    if provider not in {"spdr", "ishares"}:
        raise ValueError("Bulk holdings ingestion supports spdr and ishares")
    if refresh and (offline or not authorized):
        raise ValueError("Refresh requires authorized online retrieval")
    if not isinstance(delay, (int, float)) or not math.isfinite(delay) or delay < 0:
        raise ValueError("delay must be finite and nonnegative")
    if progress is not None and not callable(progress):
        raise ValueError("progress must be callable")
    if min_as_of is not None:
        min_as_of = date.fromisoformat(min_as_of).isoformat()
    offline = offline or not authorized
    products = {}
    if provider == "ishares":
        catalog = fetch_catalog(provider="ishares", authorized=authorized, offline=offline)
        products = {row["symbol"]: row for row in catalog.to_dict("records")}
        available = sorted(products)
    else:
        with ETFStore(path) as store:
            _bootstrap_catalog(store, path)
            available = store.list()
        available = available.loc[available.source.eq("State Street"), "symbol"].tolist()
        if not available and not offline:
            refresh_catalog(provider=provider, authorized=authorized, path=path)
            with ETFStore(path) as store:
                frame = store.list()
            available = frame.loc[frame.source.eq("State Street"), "symbol"].tolist()
    if not available:
        raise ETFError(f"No {provider} funds; import the catalog first")
    if symbols is not None:
        if isinstance(symbols, str):
            symbols = [symbols]
        requested = dict.fromkeys(_required(s, "Symbol").upper() for s in symbols)
        missing = sorted(set(requested) - set(available))
        if missing:
            raise ValueError(f"Funds not in {provider} catalog: {', '.join(missing)}")
        available = sorted(requested)
    records = []
    eligible = None
    attempted = False
    with ETFStore(path) as store:
        for symbol in available:
            outcome = dict(symbol=symbol, status="cached", as_of=None,
                           holdings_count=None, excluded_rows=None, error=None)
            try:
                cached = None
                if not refresh:
                    try:
                        cached = store.holdings(symbol, min_as_of=min_as_of)
                    except ETFError:
                        pass
                if cached is None:
                    if eligible is None:
                        eligible = _eligible_listings(offline=offline)
                    if attempted and not offline and delay:
                        time.sleep(delay)
                    attempted = True
                    cached = _load_issuer_holdings(store, symbol, authorized=authorized,
                        offline=offline, refresh=refresh or (min_as_of is not None and not offline),
                        min_as_of=min_as_of, eligible=eligible, product=products.get(symbol))
                    outcome["status"] = "loaded"
                    outcome["excluded_rows"] = cached.attrs.get("excluded_rows")
                outcome["as_of"] = cached["as_of"].iloc[0]
                outcome["holdings_count"] = len(cached)
            except (SourceError, ValueError, OSError, BadZipFile) as exc:
                outcome["status"] = "failed"
                outcome["error"] = str(exc)
                # Report the retained snapshot, if any, even if stale.
                try:
                    retained = store.holdings(symbol)
                except ETFError:
                    pass
                else:
                    outcome["as_of"] = retained["as_of"].iloc[0]
                    outcome["holdings_count"] = len(retained)
            records.append(outcome)
            if progress is not None:
                progress(outcome.copy())
    result = pd.DataFrame(records, columns=["symbol", "status", "as_of",
                              "holdings_count", "excluded_rows", "error"])
    result.attrs["summary"] = {status: int(result.status.eq(status).sum())
                              for status in ("loaded", "cached", "failed")}
    return result


def containing(symbol, *, path=None):
    with ETFStore(path) as store:
        return store.containing(symbol)




# Explicit benchmark crosswalk, not a constituent classification or licensed GICS feed.
# Exact benchmark names only; unmatched products remain unclassified.
SPDR_FOCUS = {
    "Communication Services Select Sector Index": ("Communication Services", ""),
    "Consumer Discretionary Select Sector Index": ("Consumer Discretionary", ""),
    "Consumer Staples Select Sector Index": ("Consumer Staples", ""),
    "Energy Select Sector Index": ("Energy", ""),
    "Financial Select Sector Index": ("Financials", ""),
    "Health Care Select Sector Index": ("Health Care", ""),
    "Industrial Select Sector Index": ("Industrials", ""),
    "Materials Select Sector Index": ("Materials", ""),
    "Real Estate Select Sector Index": ("Real Estate", ""),
    "Technology Select Sector Index": ("Information Technology", ""),
    "Utilities Select Sector Index": ("Utilities", ""),
    "S&P Retail Select Industry Index": ("Consumer Discretionary", "Retail"),
    "S&P Retail Select Industry Index (TM)": ("Consumer Discretionary", "Retail"),
    "S&P Banks Select Industry Index": ("Financials", "Banks"),
    "S&P Regional Banks Select Industry Index": ("Financials", "Regional Banks"),
    "S&P Biotechnology Select Industry Index": ("Health Care", "Biotechnology"),
    "S&P Semiconductor Select Industry Index": ("Information Technology", "Semiconductors"),
    "S&P Homebuilders Select Industry Index": ("Consumer Discretionary", "Homebuilders"),
}


def import_catalog(frame, *, provider, path=None):
    """Import dated issuer metadata and exact benchmark focus in one transaction.

    Unknown benchmark names are left unclassified. Undated catalog rows are
    rejected rather than substituting a retrieval date for a source date.
    """
    if provider != "spdr":
        raise ETFError("Dated catalog ingestion is currently supported for SPDR")
    required = {"symbol", "name", "source", "as_of", "Primary Index"}
    if not required.issubset(frame.columns) or frame.empty:
        raise ETFError("Missing SPDR catalog fields or empty catalog")
    if frame["symbol"].duplicated().any():
        raise ETFError("Duplicate catalog symbols")
    rows = []
    for row in frame.to_dict("records"):
        symbol = _required(row["symbol"], "Symbol").upper()
        name = _required(row["name"], "Name")
        source = _required(row["source"], "Source")
        if source != "State Street":
            raise ETFError("Unexpected SPDR source")
        stamp = date.fromisoformat(row["as_of"]).isoformat()
        ratio = row.get("Gross Expense Ratio")
        if pd.isna(ratio) or str(ratio).strip() in {"", "-"}:
            ratio = None
        else:
            if not str(ratio).strip().endswith("%"):
                raise ETFError("Expected percentage expense ratio")
            ratio = _fraction(float(str(ratio).strip()[:-1]) / 100)
        benchmark = str(row["Primary Index"]).strip().rstrip("®™").strip()
        rows.append((symbol, name, source, stamp, ratio, SPDR_FOCUS.get(benchmark)))
    classified = 0
    with ETFStore(path) as store, store.db:
        store.db.execute("BEGIN IMMEDIATE")
        for symbol, name, source, stamp, ratio, focus in rows:
            ident = store._instrument(symbol, "EQUITY", name=name)
            prior = store.db.execute("SELECT source,as_of FROM etf_catalog WHERE instrument_id=?",
                                     (ident,)).fetchone()
            if prior is not None and prior["as_of"] > stamp:
                continue
            store.db.execute(
                "INSERT INTO etf_catalog(instrument_id,source,as_of,issuer,expense_ratio) "
                "VALUES (?,?,?,?,?) ON CONFLICT(instrument_id) DO UPDATE SET "
                "source=excluded.source,as_of=excluded.as_of,issuer=excluded.issuer,"
                "expense_ratio=excluded.expense_ratio",
                (ident, source, stamp, source, ratio))
            store.db.execute("DELETE FROM etf_focus WHERE instrument_id=? AND taxonomy=? AND source=?",
                             (ident, "tradeplans-benchmark-focus", source))
            if focus:
                store.db.execute("INSERT INTO etf_focus VALUES (?,?,?,?,?,?)",
                                 (ident, "tradeplans-benchmark-focus", source, *focus, stamp))
                classified += 1
    return {"catalog_rows": len(rows), "classified": classified}


def refresh_catalog(*, provider="spdr", path=None, **kwargs):
    """Fetch or reuse raw catalog, then atomically populate the local database."""
    if provider != "spdr":
        raise ETFError("Dated catalog ingestion is currently supported for SPDR")
    frame = fetch_catalog(provider=provider, **kwargs)
    frame.attrs["import_summary"] = import_catalog(frame, provider=provider, path=path)
    return frame


def _bootstrap_catalog(store, path):
    """Populate an empty catalog from existing validated files, never network."""
    if store.db.execute("SELECT 1 FROM etf_focus LIMIT 1").fetchone():
        return
    from tradeplans.analytics.symbols import SourceError
    try:
        frame = fetch_catalog(provider="spdr", offline=True)
    except SourceError as exc:
        if "Offline catalog miss" in str(exc):
            return
        raise
    import_catalog(frame, provider="spdr", path=path)




def refresh(symbol, *, provider, file=None, url=None, authorized=False,
            path=None, symbol_map=None, complete=False, **kwargs):
    """Persist a verified US direct-equity projection, never derivative exposure.

    Caller confirms complete report and fund identity, and maps issuer tickers
    to canonical US equity symbols. Non-equity rows are excluded explicitly.
    """
    if not complete or symbol_map is None:
        raise ETFError("Confirm complete report and provide verified symbol mapping")
    frame = fetch_holdings(symbol, provider=provider, file=file, url=url,
                           authorized=authorized, **kwargs)
    equities = frame[frame["asset_class"].astype(str).str.strip().str.casefold() == "equity"]
    if equities.empty:
        raise ETFError("No explicitly classified direct equity holdings")
    members = []
    for ticker, weight in zip(equities["provider_symbol"], equities["weight"]):
        if ticker not in symbol_map:
            raise ETFError(f"Unmapped issuer symbol: {ticker}")
        members.append((symbol_map[ticker], None if pd.isna(weight) else float(weight)))
    with ETFStore(path) as store:
        store.replace_holdings(symbol, members, source=frame["source"].iloc[0],
                               as_of=frame["as_of"].iloc[0])
    return frame
