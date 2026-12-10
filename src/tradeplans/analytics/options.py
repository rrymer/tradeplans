"""Capture provider-native option chains; archive per-contract observations on request."""
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import math
import pandas as pd

from tradeplans.brokers.schwab.market_data import get_option_chain, _symbol, _iso_date
from tradeplans.brokers.schwab.api import SchwabAPIError
from tradeplans.brokers.schwab.auth import AuthError
from tradeplans.store.watchlists import WatchlistStore

SOURCE = "Schwab"


class OptionHistoryError(ValueError):
    """Invalid chain or inconsistent contract identity."""


def _json(value):
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _real(value, *, nonnegative=False, greek=False):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    # Common unavailable-value markers; do not mistake legitimate zero for missing.
    if not math.isfinite(number) or number in (-999.0, -9999.0):
        return None
    if greek and number in (999.0, 9999.0):
        return None
    return None if nonnegative and number < 0 else number


def _integer(value, *, nonnegative=True):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number != number.to_integral_value():
            return None
        if not -(2**63) <= number < 2**63 or (nonnegative and number < 0):
            return None
        if number in (-999, -9999):
            return None
        return int(number)
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        return None


def _boolean(value):
    return int(value) if type(value) is bool else None


def _text(value):
    return value if isinstance(value, str) and value.strip() else None


def _strike(value):
    try:
        mills = Decimal(str(value)) * 1000
        if not mills.is_finite() or mills < 0 or mills >= 2**63 or mills != mills.to_integral_value():
            raise ValueError
        return int(mills)
    except (InvalidOperation, ValueError, TypeError, OverflowError) as exc:
        raise OptionHistoryError(f"Unsupported strike precision/value: {value}") from exc


def _expiration(value):
    if not isinstance(value, str):
        raise OptionHistoryError("Missing expiration date")
    # Schwab map keys carry DTE; contract dates may carry a time suffix.
    head = value[:10]
    try:
        return date.fromisoformat(head).isoformat()
    except ValueError as exc:
        raise OptionHistoryError(f"Invalid expiration date: {value}") from exc


def _pick(row, *keys):
    for key in keys:
        if key in row and row[key] is not None:
            return row[key]
    return None


def _contract(row, side, expiry, strike):
    symbol = _text(row.get("symbol"))
    if symbol is None:
        raise OptionHistoryError("Missing option symbol")
    if row.get("putCall", side) != side:
        raise OptionHistoryError(f"Option side mismatch: {symbol}")
    if "expirationDate" in row and _expiration(row["expirationDate"]) != expiry:
        raise OptionHistoryError(f"Option expiration mismatch: {symbol}")
    if "strikePrice" in row and _strike(row["strikePrice"]) != strike:
        raise OptionHistoryError(f"Option strike mismatch: {symbol}")
    deliverables = row.get("optionDeliverablesList")
    if deliverables is not None and not isinstance(deliverables, list):
        raise OptionHistoryError(f"Invalid deliverables: {symbol}")
    multiplier = _real(row.get("multiplier"), nonnegative=True)
    return dict(symbol=symbol, option_root=_text(row.get("optionRoot")),
                expiration_date=expiry, put_call=side, strike_mills=strike,
                description=_text(row.get("description")), expiration_type=_text(row.get("expirationType")),
                last_trading_day_ms=_integer(row.get("lastTradingDay")),
                multiplier=multiplier if multiplier else None, settlement_type=_text(row.get("settlementType")),
                is_index_option=_boolean(row.get("isIndexOption")), is_mini=_boolean(row.get("isMini")),
                is_nonstandard=_boolean(row.get("isNonStandard")), deliverable_note=_text(row.get("deliverableNote")),
                deliverables_json=_json(deliverables) if deliverables is not None else None)


_PRICE_FIELDS = {"bid":("bidPrice","bid"), "ask":("askPrice","ask"),
                 "last":("lastPrice","last"), "mark":("markPrice","mark"),
                 "open":("openPrice","open"), "high":("highPrice","high"),
                 "low":("lowPrice","low"), "close":("closePrice","close")}
_GREEKS = ("delta","gamma","theta","vega","rho")


def _observation(row, contract):
    obs = {field:_real(_pick(row,*keys), nonnegative=True) for field,keys in _PRICE_FIELDS.items()}
    obs.update({field:_real(row.get(field),greek=True) for field in _GREEKS})
    if obs["delta"] is not None and not -1 <= obs["delta"] <= 1:
        obs["delta"] = None
    obs.update({field:_integer(_pick(row,*keys)) for field,keys in {
        "quote_time_ms":("quoteTimeInLong","quoteTime"), "trade_time_ms":("tradeTimeInLong","tradeTime"),
        "trade_date_ms":("tradeDate",), "bid_size":("bidSize",), "ask_size":("askSize",),
        "last_size":("lastSize",), "volume":("totalVolume","volume"), "open_interest":("openInterest",),
        "days_to_expiration":("daysToExpiration",)}.items()})
    obs.update({field:_real(row.get(key),nonnegative=True,greek=True) for field,key in {
        "implied_volatility":"volatility","theoretical_volatility":"theoreticalVolatility",
        "intrinsic_value":"intrinsicValue","theoretical_option_value":"theoreticalOptionValue"}.items()})
    obs.update({field:_real(row.get(key)) for field,key in {
        "time_value":"timeValue","net_change":"netChange","percent_change":"percentChange",
        "mark_change":"markChange","mark_percent_change":"markPercentChange"}.items()})
    obs["is_in_the_money"] = _boolean(_pick(row,"isInTheMoney","inTheMoney"))
    obs["exchange_name"] = _text(row.get("exchangeName"))
    obs["contract_terms_json"] = _json({key:value for key,value in contract.items() if key != "symbol"})
    return obs


def _parse(chain, symbol, contract_type, from_date, to_date):
    if not isinstance(chain, dict) or not isinstance(chain.get("symbol"),str) or _symbol(chain["symbol"]) != symbol:
        raise OptionHistoryError("Chain underlying symbol mismatch")
    if chain.get("status") != "SUCCESS":
        raise OptionHistoryError("Provider did not report a successful chain")
    if chain.get("strategy", "SINGLE") != "SINGLE":
        raise OptionHistoryError("Only SINGLE option chains are supported")
    underlying = chain.get("underlying")
    if underlying is None:
        underlying = {}
    if not isinstance(underlying,dict):
        raise OptionHistoryError("Invalid underlying quote")
    if underlying.get("symbol") and _symbol(underlying["symbol"]) != symbol:
        raise OptionHistoryError("Underlying quote symbol mismatch")
    rows = {}
    for side, field in (("CALL","callExpDateMap"),("PUT","putExpDateMap")):
        wanted = contract_type in ("ALL",side)
        expirations = chain.get(field, {} if not wanted else None)
        if not isinstance(expirations,dict):
            raise OptionHistoryError(f"Missing or invalid {field}")
        if not wanted and expirations:
            raise OptionHistoryError("Unexpected contract side")
        for expiry_key, strikes in expirations.items():
            expiry = _expiration(expiry_key)
            if (from_date and expiry < from_date) or (to_date and expiry > to_date):
                raise OptionHistoryError("Contract outside requested expiration bounds")
            if not isinstance(strikes,dict):
                raise OptionHistoryError("Invalid strike map")
            for strike_key, contracts in strikes.items():
                strike = _strike(strike_key)
                if isinstance(contracts,dict):
                    contracts = [contracts]
                if not isinstance(contracts,list) or not contracts:
                    raise OptionHistoryError("Invalid contract list")
                for raw in contracts:
                    if not isinstance(raw,dict):
                        raise OptionHistoryError("Invalid option contract")
                    contract = _contract(raw,side,expiry,strike)
                    observation = _observation(raw,contract)
                    key = contract["symbol"]
                    if key in rows and rows[key] != (contract,observation):
                        raise OptionHistoryError(f"Conflicting duplicate option: {key}")
                    rows[key] = (contract,observation)
    if not rows:
        raise OptionHistoryError("No contracts returned")
    count = chain.get("numberOfContracts")
    if count is not None and _integer(count) != len(rows):
        raise OptionHistoryError("Returned contract count differs from provider count")
    snapshot = dict(is_delayed=_boolean(chain.get("isDelayed")),
                    underlying_price=_real(chain.get("underlyingPrice"),nonnegative=True),
                    underlying_bid=_real(underlying.get("bid"),nonnegative=True),
                    underlying_ask=_real(underlying.get("ask"),nonnegative=True),
                    underlying_last=_real(underlying.get("last"),nonnegative=True),
                    underlying_mark=_real(underlying.get("mark"),nonnegative=True),
                    underlying_quote_time_ms=_integer(underlying.get("quoteTime")),
                    underlying_trade_time_ms=_integer(underlying.get("tradeTime")),
                    interest_rate=_real(chain.get("interestRate")),volatility=_real(chain.get("volatility"),nonnegative=True),
                    contract_count=len(rows))
    return snapshot, rows


def _insert(db, table, record):
    # All identifiers originate from fixed internal mappings, never user input.
    keys = ",".join(record)
    marks = ",".join("?" for _ in record)
    return db.execute(f"INSERT INTO {table} ({keys}) VALUES ({marks})",tuple(record.values())).lastrowid


def _identity(db, underlying_id, contract, stamp):
    existing = db.execute("SELECT * FROM option_contracts WHERE source=? AND symbol=?",
                          (SOURCE,contract["symbol"])).fetchone()
    if existing is None:
        return _insert(db,"option_contracts",dict(underlying_instrument_id=underlying_id,source=SOURCE,
                       first_seen_ms=stamp,**contract))
    for key, value in dict(underlying_instrument_id=underlying_id,**{k:contract[k] for k in
                         ("expiration_date","put_call","strike_mills")}).items():
        if existing[key] != value:
            raise OptionHistoryError(f"Conflicting contract identity: {contract['symbol']}")
    # Only fill missing catalog properties; point-in-time terms belong to observations.
    mutable = {k:v for k,v in contract.items() if k not in
               {"symbol","expiration_date","put_call","strike_mills"} and v is not None and existing[k] is None}
    if mutable:
        db.execute("UPDATE option_contracts SET "+",".join(f"{k}=?" for k in mutable)+" WHERE id=?",
                   (*mutable.values(),existing["id"]))
    return existing["id"]


def populate(underlying, *, cache=False, contract_type="ALL", from_date=None,
             to_date=None, strike_count=None, path=None, chain_loader=None):
    """Fetch once, persist capture and catalog, optionally archive every observation.

    Returns a normalized current-chain DataFrame even with cache=False. No
    observation history is written unless cache=True. Failed captures are logged
    and re-raised. The unbounded request is not a guarantee of provider completeness.
    """
    symbol = _symbol(underlying)
    if type(cache) is not bool:
        raise ValueError("cache must be boolean")
    if not isinstance(contract_type,str) or contract_type.upper() not in {"ALL","CALL","PUT"}:
        raise ValueError("contract_type must be ALL, CALL or PUT")
    contract_type = contract_type.upper()
    from_date = _iso_date(from_date,"from_date") if from_date is not None else None
    to_date = _iso_date(to_date,"to_date") if to_date is not None else None
    if from_date and to_date and from_date > to_date:
        raise ValueError("from_date must not exceed to_date")
    if strike_count is not None and (type(strike_count) is not int or strike_count < 1):
        raise ValueError("strike_count must be a positive integer")
    request = dict(contract_type=contract_type,from_date=from_date,to_date=to_date,
                   strike_count=strike_count,include_underlying_quote=True)
    request_json = _json(dict(request,cache=cache,strategy="SINGLE"))
    loader = chain_loader or get_option_chain
    with WatchlistStore(path) as store:
        ident = store.register_instrument(symbol,asset_type="INDEX" if symbol.startswith("$") else "EQUITY")
        try:
            chain = loader(symbol,**request)
            stamp = int(datetime.now(timezone.utc).timestamp()*1000)
            snapshot, rows = _parse(chain,symbol,contract_type,from_date,to_date)
            with store.db:
                store.db.execute("BEGIN IMMEDIATE")
                capture = _insert(store.db,"option_chain_snapshots",dict(
                    underlying_instrument_id=ident,source=SOURCE,captured_at_ms=stamp,
                    request_json=request_json,status="success",**snapshot))
                output = []
                for contract, obs in rows.values():
                    contract_id = _identity(store.db,ident,contract,stamp)
                    key = dict(snapshot_id=capture,contract_id=contract_id,underlying_instrument_id=ident,source=SOURCE)
                    if cache:
                        _insert(store.db,"option_observations",dict(key,**obs))
                    output.append(dict(key,**contract,**obs,captured_at_ms=stamp,
                                       underlying=symbol,underlying_price=snapshot["underlying_price"],
                                       strike=contract["strike_mills"]/1000))
        except (SchwabAPIError,AuthError,ValueError,TypeError,OverflowError) as exc:
            with store.db:
                _insert(store.db,"option_chain_snapshots",dict(underlying_instrument_id=ident,source=SOURCE,
                    captured_at_ms=int(datetime.now(timezone.utc).timestamp()*1000),
                    request_json=request_json,status="failed",error=str(exc),contract_count=0))
            raise
    frame = pd.DataFrame(output).sort_values(["expiration_date","put_call","strike_mills","symbol"]).reset_index(drop=True)
    frame.attrs.update(snapshot_id=capture,observations_cached=cache,contract_count=len(frame))
    return frame


def contracts(underlying, *, path=None):
    """Local contract catalog, including expired contracts."""
    with WatchlistStore(path) as store:
        return pd.read_sql_query("SELECT c.* FROM option_contracts c JOIN instruments i "
            "ON i.id=c.underlying_instrument_id WHERE i.symbol=? AND c.source=? "
            "ORDER BY c.expiration_date,c.put_call,c.strike_mills,c.symbol",store.db,
            params=(_symbol(underlying),SOURCE))


def snapshots(underlying, *, path=None):
    """Local capture log with persisted observation counts."""
    with WatchlistStore(path) as store:
        return pd.read_sql_query("SELECT s.*,(SELECT COUNT(*) FROM option_observations o WHERE o.snapshot_id=s.id) "
            "AS observation_count FROM option_chain_snapshots s JOIN instruments i "
            "ON i.id=s.underlying_instrument_id WHERE i.symbol=? AND s.source=? ORDER BY s.captured_at_ms,s.id",
            store.db,params=(_symbol(underlying),SOURCE))


def observations(underlying, *, snapshot_id=None, symbol=None, path=None):
    """Read archived observations only, optionally selecting one snapshot or contract."""
    sql = ("SELECT o.*,c.symbol,c.expiration_date,c.put_call,c.strike_mills,c.option_root,"
           "s.captured_at_ms,s.underlying_price FROM option_observations o "
           "JOIN option_contracts c ON c.id=o.contract_id JOIN option_chain_snapshots s ON s.id=o.snapshot_id "
           "JOIN instruments i ON i.id=o.underlying_instrument_id WHERE i.symbol=? AND o.source=?")
    params = [_symbol(underlying),SOURCE]
    if snapshot_id is not None:
        sql += " AND o.snapshot_id=?"
        params.append(snapshot_id)
    if symbol is not None:
        sql += " AND c.symbol=?"
        params.append(symbol)
    with WatchlistStore(path) as store:
        frame = pd.read_sql_query(sql+" ORDER BY s.captured_at_ms,s.id,c.expiration_date,c.put_call,c.strike_mills,c.symbol",
                                  store.db,params=params)
    frame["strike"] = frame["strike_mills"]/1000
    return frame
