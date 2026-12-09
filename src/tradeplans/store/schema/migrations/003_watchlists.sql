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
