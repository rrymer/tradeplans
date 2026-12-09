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
