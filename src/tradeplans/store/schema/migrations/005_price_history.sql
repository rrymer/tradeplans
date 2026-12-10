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
