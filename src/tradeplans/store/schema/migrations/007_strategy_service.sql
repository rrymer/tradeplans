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
    exit_detail TEXT
);
CREATE UNIQUE INDEX installed_strategy ON strategy_service(strategy_id) WHERE current=1;
CREATE UNIQUE INDEX installed_path ON strategy_service(file_path) WHERE current=1;
