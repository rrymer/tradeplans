-- Current schema, version 8. Keep synchronized with migrations.
CREATE TABLE positions (
    id TEXT PRIMARY KEY,
    instrument_key TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_seen TEXT
);
CREATE UNIQUE INDEX active_instrument
    ON positions(instrument_key) WHERE active=1;
CREATE TABLE pending_orders (
    id TEXT PRIMARY KEY,
    instrument_key TEXT NOT NULL,
    schwab_location TEXT,
    state TEXT NOT NULL DEFAULT 'submitted_unknown',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Durable strategy execution, separate from the account position cache.
CREATE TABLE strategy_instance (
    instance_id TEXT PRIMARY KEY,
    definition_hash TEXT NOT NULL,
    account_key TEXT NOT NULL,
    active_step_key TEXT NOT NULL,
    suspended INTEGER NOT NULL DEFAULT 0 CHECK(suspended IN (0,1))
);
CREATE TABLE strategy_event (
    instance_id TEXT NOT NULL REFERENCES strategy_instance(instance_id),
    sequence INTEGER NOT NULL CHECK(sequence > 0),
    kind TEXT NOT NULL,
    step_key TEXT,
    action_path TEXT,
    invocation_id TEXT,
    occurred_at TEXT NOT NULL,
    data_json TEXT NOT NULL,
    PRIMARY KEY(instance_id, sequence)
);
CREATE TABLE action_invocation (
    instance_id TEXT NOT NULL REFERENCES strategy_instance(instance_id),
    invocation_id TEXT NOT NULL,
    step_key TEXT NOT NULL,
    action_path TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    payload_json TEXT,
    order_id INTEGER,
    resolved INTEGER NOT NULL DEFAULT 0 CHECK(resolved IN (0,1)),
    PRIMARY KEY(instance_id, invocation_id)
);
CREATE UNIQUE INDEX one_unresolved_invocation
    ON action_invocation(instance_id) WHERE resolved=0;
CREATE TABLE broker_order_link (
    account_key TEXT NOT NULL,
    order_id INTEGER NOT NULL CHECK(order_id > 0),
    instance_id TEXT NOT NULL,
    invocation_id TEXT NOT NULL,
    PRIMARY KEY(account_key, order_id),
    UNIQUE(instance_id, invocation_id),
    FOREIGN KEY(instance_id, invocation_id)
        REFERENCES action_invocation(instance_id, invocation_id)
);
CREATE TABLE strategy_owned_leg (
    instance_id TEXT NOT NULL REFERENCES strategy_instance(instance_id),
    target TEXT NOT NULL,
    asset_type TEXT NOT NULL,
    symbol TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    PRIMARY KEY(instance_id, target, asset_type, symbol)
);
CREATE TABLE broker_fill_projection (
    account_key TEXT NOT NULL,
    order_id INTEGER NOT NULL,
    leg_index INTEGER NOT NULL,
    filled_quantity INTEGER NOT NULL CHECK(filled_quantity >= 0),
    PRIMARY KEY(account_key, order_id, leg_index),
    FOREIGN KEY(account_key, order_id)
        REFERENCES broker_order_link(account_key, order_id)
);

-- Shared security master and named watchlists (independent of holdings).
CREATE TABLE instruments (
    id INTEGER PRIMARY KEY,
    symbol TEXT NOT NULL CHECK(length(trim(symbol)) > 0 AND symbol = upper(trim(symbol))),
    asset_type TEXT NOT NULL CHECK(length(trim(asset_type)) > 0 AND asset_type = upper(trim(asset_type))),
    exchange TEXT CHECK(exchange IS NULL OR (length(trim(exchange)) > 0 AND exchange = upper(trim(exchange)))),
    name TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(asset_type, symbol)
);
CREATE TABLE watchlists (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE CHECK(length(trim(name)) > 0 AND name = trim(name)),
    kind TEXT NOT NULL DEFAULT 'user' CHECK(kind IN ('user','system')),
    source TEXT,
    as_of TEXT,
    last_successful_refresh TEXT,
    last_refresh_attempt TEXT,
    refresh_status TEXT CHECK(refresh_status IN ('success','failed')),
    refresh_error TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK(kind = 'user' OR (source IS NOT NULL AND length(trim(source)) > 0))
);
CREATE TABLE watchlist_members (
    watchlist_id INTEGER NOT NULL REFERENCES watchlists(id) ON DELETE CASCADE,
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    weight REAL CHECK(weight IS NULL OR (typeof(weight) IN ('real','integer') AND weight >= 0 AND weight <= 1)),
    PRIMARY KEY(watchlist_id, instrument_id)
);
CREATE INDEX watchlist_members_instrument ON watchlist_members(instrument_id);
CREATE TABLE instrument_classifications (
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    taxonomy TEXT NOT NULL CHECK(length(trim(taxonomy)) > 0),
    source TEXT NOT NULL CHECK(length(trim(source)) > 0),
    sector TEXT,
    industry TEXT,
    as_of TEXT,
    PRIMARY KEY(instrument_id, taxonomy, source)
);


-- ETF-specific metadata and focus, not constituent company classifications.
CREATE TABLE etf_catalog (
    instrument_id INTEGER PRIMARY KEY REFERENCES instruments(id),
    source TEXT NOT NULL,
    as_of TEXT NOT NULL,
    issuer TEXT,
    expense_ratio REAL CHECK(expense_ratio IS NULL OR expense_ratio BETWEEN 0 AND 1),
    holdings_watchlist_id INTEGER UNIQUE REFERENCES watchlists(id)
);
CREATE TABLE etf_focus (
    instrument_id INTEGER NOT NULL REFERENCES etf_catalog(instrument_id),
    taxonomy TEXT NOT NULL,
    source TEXT NOT NULL,
    sector TEXT NOT NULL,
    industry TEXT NOT NULL DEFAULT '',
    as_of TEXT NOT NULL,
    PRIMARY KEY(instrument_id,taxonomy,source,sector,industry)
);

-- Provider-native OHLCV observations shared across watchlists.
CREATE TABLE price_candles (
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    source TEXT NOT NULL,
    frequency_type TEXT NOT NULL CHECK(frequency_type IN ('minute','daily','weekly','monthly')),
    frequency INTEGER NOT NULL CHECK(frequency > 0),
    extended_hours INTEGER NOT NULL CHECK(extended_hours IN (0,1)),
    timestamp_ms INTEGER NOT NULL CHECK(timestamp_ms >= 0),
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    volume INTEGER NOT NULL CHECK(volume >= 0),
    retrieved_at TEXT NOT NULL,
    CHECK(high >= open AND high >= close AND high >= low AND low <= open AND low <= close),
    PRIMARY KEY(instrument_id,source,frequency_type,frequency,extended_hours,timestamp_ms)
) WITHOUT ROWID;
CREATE TABLE price_history_refresh (
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    source TEXT NOT NULL,
    frequency_type TEXT NOT NULL,
    frequency INTEGER NOT NULL,
    extended_hours INTEGER NOT NULL CHECK(extended_hours IN (0,1)),
    last_attempt TEXT NOT NULL,
    last_success TEXT,
    status TEXT NOT NULL CHECK(status IN ('success','failed')),
    error TEXT,
    PRIMARY KEY(instrument_id,source,frequency_type,frequency,extended_hours)
);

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
CREATE TABLE strategy_service (
    service_id TEXT PRIMARY KEY,
    strategy_id TEXT NOT NULL,
    file_path TEXT NOT NULL,
    definition_hash TEXT NOT NULL,
    service_name TEXT NOT NULL,
    current INTEGER NOT NULL CHECK(current IN (0,1)),
    instance_id TEXT UNIQUE,
    submit INTEGER NOT NULL DEFAULT 0 CHECK(submit IN (0,1)),
    resuming INTEGER NOT NULL DEFAULT 0 CHECK(resuming IN (0,1)),
    state TEXT NOT NULL,
    pid INTEGER,
    process_started_at TEXT,
    installed_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    exit_detail TEXT,
    passive INTEGER NOT NULL DEFAULT 0 CHECK(passive IN (0,1) AND (passive=0 OR (submit=0 AND resuming=0))),
    last_observation TEXT CHECK(last_observation IS NULL OR passive=1)
);
CREATE UNIQUE INDEX installed_strategy ON strategy_service(strategy_id) WHERE current=1;
CREATE UNIQUE INDEX installed_path ON strategy_service(file_path) WHERE current=1;
