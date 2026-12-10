-- Option identity, coherent chain captures and historical per-contract observations.
CREATE TABLE option_contracts (
    id INTEGER PRIMARY KEY,
    underlying_instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    source TEXT NOT NULL CHECK(length(trim(source)) > 0),
    symbol TEXT NOT NULL CHECK(length(trim(symbol)) > 0),
    option_root TEXT,
    expiration_date TEXT NOT NULL CHECK(length(expiration_date)=10 AND date(expiration_date) IS NOT NULL AND date(expiration_date)=expiration_date),
    put_call TEXT NOT NULL CHECK(put_call IN ('PUT','CALL')),
    strike_mills INTEGER NOT NULL CHECK(typeof(strike_mills)='integer' AND strike_mills >= 0),
    description TEXT,
    expiration_type TEXT,
    last_trading_day_ms INTEGER,
    multiplier REAL CHECK(multiplier IS NULL OR multiplier > 0),
    settlement_type TEXT,
    is_index_option INTEGER CHECK(is_index_option IN (0,1)),
    is_mini INTEGER CHECK(is_mini IN (0,1)),
    is_nonstandard INTEGER CHECK(is_nonstandard IN (0,1)),
    deliverable_note TEXT,
    deliverables_json TEXT CHECK(deliverables_json IS NULL OR (json_valid(deliverables_json) AND json_type(deliverables_json)='array')),
    first_seen_ms INTEGER NOT NULL CHECK(typeof(first_seen_ms)='integer' AND first_seen_ms >= 0),
    UNIQUE(source,symbol),
    UNIQUE(id,underlying_instrument_id,source)
);
CREATE INDEX option_contracts_chain ON option_contracts(underlying_instrument_id,source,expiration_date,put_call,strike_mills);
CREATE TABLE option_chain_snapshots (
    id INTEGER PRIMARY KEY,
    underlying_instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    source TEXT NOT NULL CHECK(length(trim(source)) > 0),
    captured_at_ms INTEGER NOT NULL CHECK(typeof(captured_at_ms)='integer' AND captured_at_ms >= 0),
    request_json TEXT NOT NULL CHECK(json_valid(request_json) AND json_type(request_json)='object'),
    status TEXT NOT NULL CHECK(status IN ('success','failed')),
    error TEXT,
    is_delayed INTEGER CHECK(is_delayed IN (0,1)),
    underlying_price REAL,
    underlying_bid REAL,
    underlying_ask REAL,
    underlying_last REAL,
    underlying_mark REAL,
    underlying_quote_time_ms INTEGER,
    underlying_trade_time_ms INTEGER,
    interest_rate REAL,
    volatility REAL,
    contract_count INTEGER NOT NULL DEFAULT 0 CHECK(typeof(contract_count)='integer' AND contract_count >= 0),
    CHECK((status='success' AND error IS NULL) OR (status='failed' AND error IS NOT NULL AND contract_count=0)),
    UNIQUE(id,underlying_instrument_id,source)
);
CREATE INDEX option_chain_snapshots_history ON option_chain_snapshots(underlying_instrument_id,source,captured_at_ms);
CREATE TABLE option_observations (
    snapshot_id INTEGER NOT NULL,
    contract_id INTEGER NOT NULL,
    underlying_instrument_id INTEGER NOT NULL,
    source TEXT NOT NULL,
    quote_time_ms INTEGER,
    trade_time_ms INTEGER,
    trade_date_ms INTEGER,
    bid REAL,
    ask REAL,
    last REAL,
    mark REAL,
    open REAL,
    high REAL,
    low REAL,
    close REAL,
    bid_size INTEGER CHECK(bid_size >= 0),
    ask_size INTEGER CHECK(ask_size >= 0),
    last_size INTEGER CHECK(last_size >= 0),
    volume INTEGER CHECK(volume >= 0),
    open_interest INTEGER CHECK(open_interest >= 0),
    implied_volatility REAL CHECK(implied_volatility >= 0),
    delta REAL,
    gamma REAL,
    theta REAL,
    vega REAL,
    rho REAL,
    intrinsic_value REAL,
    time_value REAL,
    theoretical_option_value REAL,
    theoretical_volatility REAL,
    days_to_expiration INTEGER,
    is_in_the_money INTEGER CHECK(is_in_the_money IN (0,1)),
    net_change REAL,
    percent_change REAL,
    mark_change REAL,
    mark_percent_change REAL,
    exchange_name TEXT,
    contract_terms_json TEXT CHECK(contract_terms_json IS NULL OR (json_valid(contract_terms_json) AND json_type(contract_terms_json)='object')),
    PRIMARY KEY(snapshot_id,contract_id),
    FOREIGN KEY(snapshot_id,underlying_instrument_id,source)
        REFERENCES option_chain_snapshots(id,underlying_instrument_id,source),
    FOREIGN KEY(contract_id,underlying_instrument_id,source)
        REFERENCES option_contracts(id,underlying_instrument_id,source)
) WITHOUT ROWID;
CREATE INDEX option_observations_contract_history ON option_observations(contract_id,snapshot_id);
CREATE TRIGGER option_observations_successful_capture
BEFORE INSERT ON option_observations
WHEN (SELECT status FROM option_chain_snapshots WHERE id=NEW.snapshot_id) <> 'success'
BEGIN
    SELECT RAISE(ABORT,'Option observations require a successful chain capture');
END;
