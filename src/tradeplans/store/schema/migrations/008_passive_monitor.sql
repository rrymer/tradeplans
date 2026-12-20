ALTER TABLE strategy_service ADD COLUMN passive INTEGER NOT NULL DEFAULT 0 CHECK(passive IN (0,1) AND (passive=0 OR (submit=0 AND resuming=0)));
ALTER TABLE strategy_service ADD COLUMN last_observation TEXT CHECK(last_observation IS NULL OR passive=1);
