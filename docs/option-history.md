# Option history storage (schema 6)

The analytics.options module captures chains, registers contracts and optionally archives observations.

- option_contracts: one provider-native contract identity per (source, symbol), with the exact symbol including internal spaces, underlying instrument FK, expiration date, root, put/call, integer strike in thousandths of a dollar, multiplier, settlement and deliverable metadata. Never identify a contract solely by underlying/expiration/strike/side: SPX and SPXW can coexist at those coordinates. Preserve expired contracts. The initial strike representation assumes USD option strikes representable in thousandths; ingestion must reject rather than round unsupported precision.
- option_chain_snapshots: one record per retrieval, including UTC epoch milliseconds of capture, original request parameters as JSON, success/failure, returned count, delayed flag, underlying price and quote, and chain-level interest rate/volatility. Different partial requests at the same timestamp remain distinct. A successful snapshot is not proof of a complete exchange chain.
- option_observations: one row per snapshot and contract, containing bid/ask/last/mark, session OHLC, quote and trade timestamps, sizes, volume, open interest, implied volatility, Greeks (delta/gamma/theta/vega/rho), intrinsic/time/theoretical values and DTE. Missing fields remain NULL, not zero. Implied volatility and theoretical volatility retain provider units; conversion to normalized units belongs in a later analytics layer. Schwab sentinel values must be normalized by ingestion, not treated as real Greeks. Session OHLC and volume are provider quote fields, not independently constructed option candles.
- contract_terms_json preserves point-in-time terms when reported, including adjusted deliverables, without retroactively changing historical observations. Contract metadata is an identity/catalog projection, not the authoritative historical terms record.

Composite foreign keys prevent mixing underlyings or providers across a snapshot and contract. Indexes support expiration/strike stack traversal, underlying capture history and contract history. A trigger rejects observations attached to failed captures. The collector inserts successful capture, contracts and observations in one transaction, validate actual contract_count and capture scope, and record failed attempts separately. No automatic purging, backfill or scheduling. Repeated captures append rather than overwrite; quote time is not the capture clock.

Source fields are based on the saved Schwab Market Data API chain example; the full live payload and IV units have not yet been validated. No broker calls are added by the migration.

## Population and queries

```python
from tradeplans.analytics import options
chain = options.populate('SPX')  # persist capture and catalog, return current DataFrame
chain = options.populate('SPX', cache=True)  # also append all observations
options.contracts('SPX')
options.snapshots('SPX')
options.observations('SPX', snapshot_id=chain.attrs['snapshot_id'])
```

Default request uses ALL/SINGLE with underlying quote, no date or strike-count restrictions. The saved API documentation lists optional filters but does not guarantee the server returns every listed contract when omitted. Reported numberOfContracts, when present, is validated against parsed unique contracts. Optional contract_type, from_date, to_date and strike_count narrow the request. Each success is atomic; failed provider/validation attempts are logged and re-raised. cache=False still persists snapshot and identities but does not permit historical reconstruction of prices; the returned DataFrame holds the current observation values. Catalog metadata is filled when previously unknown; historical terms are retained when cache=True. Common nonfinite/-999 and Greek +/-999 markers are converted to NULL; provider-specific sentinel semantics and IV units remain subject to live verification. No automatic collection, compression or retention policy.

CLI: tradeplans options populate SPX [--cache] [--json], options contracts SPX, options snapshots SPX, options observations SPX [--snapshot-id ID] [--contract-symbol SYMBOL].
