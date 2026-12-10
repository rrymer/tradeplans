# SQLite schema

Current version: **6** (SQLite PRAGMA user_version). The authoritative SQL
is [schema.sql](../src/tradeplans/store/schema/schema.sql). Migration 001 creates
the same layout for empty databases or adopts a validated legacy version 0
database without changing its records. Migration 002 adds durable strategy execution tables while preserving the legacy account position cache.

| Table | Column | Type | Meaning |
| --- | --- | --- | --- |
| positions | id | TEXT PRIMARY KEY | Local aggregate position UUID |
| positions | instrument_key | TEXT NOT NULL | Uppercase asset type and symbol, separated by colon |
| positions | active | INTEGER NOT NULL DEFAULT 1 | Active holding flag; retired records remain |
| positions | created_at | TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP | SQLite UTC creation time |
| positions | last_seen | TEXT | UTC last observed position time |
| pending_orders | id | TEXT PRIMARY KEY | Local order tracking UUID |
| pending_orders | instrument_key | TEXT NOT NULL | Instrument key used for reconciliation |
| pending_orders | schwab_location | TEXT | Broker order Location, if supplied |
| pending_orders | state | TEXT NOT NULL DEFAULT 'submitted_unknown' | submitted_unknown, accepted, or matched |
| pending_orders | created_at | TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP | SQLite UTC creation time |

The partial unique index active_instrument on positions(instrument_key)
WHERE active=1 prevents multiple active identities per instrument.
Retired entries remain for history. Position UUIDs represent aggregate holdings,
not individual tax lots or strategies. When exactly one pending order matches
a newly observed instrument, its tracking UUID may become the position UUID.
This is not proof of a particular fill. No foreign-key relationship between
the tables is asserted in version 1.

## Durable strategy execution (version 2)

The YAML file remains authoritative. SQLite stores its SHA-256 hash, not the definition.

| Table | Key | Purpose |
| --- | --- | --- |
| strategy_instance | instance_id | Definition hash, hashed account identity, active step and suspension flag |
| strategy_event | instance_id, sequence | Ordered event kind, step/action path, invocation ID, timestamp and JSON data |
| action_invocation | instance_id, invocation_id | Reserved action, target, exact broker payload, order ID and resolved flag |
| broker_order_link | account_key, order_id | Unique attribution to an instance and invocation |
| strategy_owned_leg | instance_id, target, asset_type, symbol | Signed attributed quantity, not aggregate holdings or tax lots |
| broker_fill_projection | account_key, order_id, leg_index | Cumulative observed filled quantity for idempotent accounting |

A partial unique index permits only one unresolved order invocation per instance. Broker order links are unique by account/order ID and by instance/invocation. The execution session uses an exclusive OS lock on the database's companion `.execution.lock` file, with short SQLite transactions and FULL synchronous commits. This is single-host coordination, not a broker-side lock.

`POSITION_ADOPTED` records an explicit local claim of existing holdings. The event and signed ownership projection are committed together; no action_invocation or broker_order_link is created. Adoption requires an active matching rule, sufficient unallocated holdings and no unresolved strategy order in that account. Claims in other instances, including suspended instances, count toward allocation. No migration is needed for this event kind. No automatic release of ownership exists.

Activation events store logical strategy ID and terminal-step metadata for instance discovery. `strategy run --list [--plan YAML]` reads existing records without activating a strategy or accessing Schwab. See [execution](execution.md) for recovery restrictions.

## Migration policy

Update the static schema and add a numbered migration for every future schema
change. Extend the migration dispatcher and version-specific validation.
Migration SQL executes inside BEGIN IMMEDIATE and updates user_version in
the same transaction; errors roll back both DDL and the version. Never
downgrade an unknown future version. Test migration against a realistic
prior-version database and ensure packaged SQL resources are available.
The validator recognizes the supported version 1, 2, 3, 4, 5 and 6 schema shapes and the validated legacy version 0 equivalent; version 0 with unrelated tables is rejected.


### Follow the execution journal

`tradeplans db tail [INSTANCE_ID] -f` follows committed events. Omit the instance ID to watch all instances, including new activations after monitoring begins. The default shows the most recent 20 events before following; `-n 0 -f` starts at the current end of the journal. The database must already exist. Global output includes `journal_cursor` (SQLite insertion rowid) alongside the original instance ID and per-instance sequence. This cursor is valid only for the current append-only database; stop and restart the reader before replacing, restoring or vacuuming that database. Tailing is read-only and does not acquire the execution lock.

## Security master and watchlists (version 3)

Migration 003 is additive and offline. Instruments use a local integer ID and a
unique uppercase (asset_type, symbol) pair, retaining punctuation and optional
exchange. This is a provisional US-market identity, not a global identifier;
conflicting known exchanges are rejected by the store. Provider identifiers and
cross-market identity mapping remain future work.

Watchlists have case-insensitive unique names, user/system ownership and nullable
source/as-of/refresh metadata. Member weights are optional fractions in [0,1].
Duplicate adds leave the original membership and weight intact. Removing a member
does not delete the instrument. Classifications are current values keyed by
instrument, taxonomy and source; missing values remain NULL.

```python
from tradeplans.store.watchlists import WatchlistStore

with WatchlistStore() as store:
    store.create("Research")
    store.add("Research", "SPY")
    print(store.members("Research"))
```

System lists reject manual add/remove through the persistence API. Provider refresh
and atomic replacement, CLI, import/export, classification filters and historical
snapshots are not implemented in this phase. Empty system lists are not evidence
of successful retrieval; inspect refresh metadata. No broker calls occur.

## ETF metadata (version 4)

Migration 004 adds `etf_catalog` and `etf_focus`, reusing instruments and system watchlists for holdings. See [ETF catalog](etfs.md). Existing version 3 development databases migrate in place.

## Price history (version 5)

Migration 005 adds instrument-level price_candles and price_history_refresh. See [time series](timeseries.md). Existing positions, orders, watchlists and ETF data are preserved.

## Option history (version 6)

Migration 006 adds option contracts, chain snapshots and per-contract observations. See [option history](option-history.md). Existing candle history is preserved.
