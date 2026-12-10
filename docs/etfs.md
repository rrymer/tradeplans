# ETF catalog (initial offline implementation, #39)

The shared SQLite security master stores ETF identity as EQUITY; etf_catalog identifies funds. ETF focus is separate from constituent classifications. Holdings use system watchlists, with fractional weights and source/as-of metadata. Migration 004 adds the ETF tables without altering existing schema 3 records.

Python: tradeplans.analytics.etfs exposes industries(), list(), get(), holdings(), containing(). CLI: tradeplans funds industries/list/show/holdings/containing. All queries are cache-only; no automatic provider requests. Use ETFStore.register, set_focus and replace_holdings to load caller-validated data. No authoritative taxonomy or issuer holdings provider has been verified or shipped. Reverse membership covers only cached funds; missing coverage is not a market-wide negative. Equity-symbol holdings only; not suitable for complete multi-asset fund accounting. No broker operations.

## Issuer ingestion

Use `fetch_holdings("IVV", provider="ishares", file="IVV.csv")` for an authorized local export.
The verified iShares IVV CSV uses Market Weight (percent), not Notional Weight.
For SPDR XLSX and Direxion CSV, provide actual symbol_column, weight_column,
asset_class_column and as_of; the formats have not been verified against actual
files. XLSX support requires optional openpyxl (uv run --with openpyxl).
fetch_catalog accepts explicit issuer export files and column mapping.
Remote URLs require authorized=True after checking permission; only the IVV URL
is built in. Bulk ZIP ingestion and automatic product discovery are not implemented.
No issuer terms have been established as permitting automated collection.

Register the fund with ETFStore.register before calling refresh. Refresh requires
complete=True and a verified symbol_map mapping provider tickers to US equity
symbols. It stores only direct equity membership, not all fund assets or exposure.
Raw DataFrames preserve derivative rows and signed market weights. Classifications
must be explicitly sourced through set_focus; no automatic inference.


Remote issuer downloads are cached after successful parsing under the selected environment's catalogs/<provider>/ directory, keyed by URL. Subsequent calls use the cached file; refresh=True requests a new file, offline=True prohibits downloads. Authorization is still required for remote requests. No automatic issuer catalog discovery is available yet.


The SPDR workbook adapter uses the observed two-row header (Ticker, Name, As of**), flattens grouped return periods, strips trailing registered/trademark marks only from normalized symbols, and preserves original provider fields. Omit as_of to use the actual report date; an explicit as_of asserts the report date, not a historical query. Total Returns as of Date remains separate. Workbook footer structure has not yet been verified.


The iShares default catalog URL is the US JSON product screener. ETF rows retain provider product IDs, source display and raw metric values, and individual metric dates. The response has no established unified report date, so as_of is null; omit the as_of argument. Raw JSON is cached only after validation. Endpoint/schema are based on public third-party documentation, not a verified live response from this environment. See https://github.com/Query-farm/vgi-etf-ishares for the endpoint reference. Direxion default HTML ingestion remains unfinished.


## Populate the queryable catalog

```python
from tradeplans.analytics import etfs
catalog = etfs.refresh_catalog(provider="spdr", authorized=True)
print(catalog.attrs["import_summary"])
print(etfs.list(industry="Retail"))
print(etfs.list(sector="Financials"))
```

On an empty focus cache, public industries/list/get also attempt to import the existing SPDR workbook offline. The exact benchmark crosswalk is a TradePlans research taxonomy, not official GICS assignments. Unknown benchmarks remain unclassified. Import preserves existing holdings links. No holdings are downloaded by catalog import; use a verified holdings report separately. iShares metadata import remains pending because its catalog has no unified source date and the current schema requires one.


SPDR holdings use the issuer's per-symbol XLSX endpoint and observed metadata. holdings('XLF', authorized=True) downloads on cache miss and persists a US-listed non-ETF USD security projection (exact ticker matches to Nasdaq directories). This is not a full portfolio or authoritative common-stock classification. Raw reports retain source rows. Reverse lookup is limited to imported snapshots. Workbook footer and complete coverage have not been verified.


Classification filters are case-insensitive and validated against cached nonblank values. Unknown or misplaced values raise plain ValueError with available choices and a sector/industry hint when applicable. Valid filters with no joint match return an empty DataFrame. An unpopulated focus cache raises ETFError.


## Bulk holdings ingestion

Run `etfs.refresh_all_holdings(provider='spdr', authorized=True)` or `uv run tradeplans funds refresh-holdings --authorized`. The result has per-fund status, snapshot date, holdings count, excluded rows (on newly loaded reports), error, and `attrs['summary']`. Previously imported snapshots are skipped unless `refresh=True` or `min_as_of` requires a newer snapshot. Optional `symbols=['XLK','SPY']` selects a subset; `offline=True` imports available raw files without network. Requests are sequential with a one-second default delay between fund attempts; this is conservative pacing, not a verified issuer limit. Failures leave prior snapshots intact; rerun to resume. CLI exits nonzero on any fund failure. `containing()` stays offline and coverage-limited. Only SPDR is supported, and funds with no eligible USD non-ETF US-listed holdings are reported as failures, not silently treated as complete portfolios.


Bulk holdings supports iShares as well as SPDR. iShares candidates come from the cached product screener; holdings URLs use validated product page paths and IDs. Because the screener has no common date, successful holdings imports register fund identity with the actual holdings report date; failed or not-yet-loaded iShares funds are not counted in SQLite catalog coverage. The batch report covers all attempted candidates. iShares membership is limited to explicit Equity rows with US ISINs and exact US-listed non-ETF ticker matches. International securities, derivatives and other asset classes are not included.
