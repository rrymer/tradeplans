# Reference data (issue #23, phase 1)

The module is `tradeplans.analytics.symbols`. Imports have no network or database side effects.
The transport and parsers are independent of Schwab, CLI and SQLite.

## Source status

- Nasdaq Trader: documented symbol directory formats at https://www.nasdaqtrader.com/Trader.aspx?id=SymbolDirDefs .
  HTTPS files under https://www.nasdaqtrader.com/dynamic/SymDir/ .
  Fetch both listing files and exclude test issues. Preserve punctuation and exchange codes;
  symbols are not yet canonical broker identifiers. Timestamp is file creation time, not trade date.
  Public listing lookup terms are described at https://www.nasdaqtrader.com/Trader.aspx?id=symbollookup .
- OCC: documented batch endpoint at https://www.theocc.com/specialpages/batch-processing-changes .
  Explicit report date and raw XML download only. Do not treat raw response as validated membership.
- Cboe weekly options: https://www.cboe.com/markets/us/options/symbol-directory/weeklys-options .
  Exchange-specific coverage; download schema and terms still require verification.
- iShares holdings: https://www.ishares.com/us/products/239726/ishares-core-s-and-p-500-etf-ivv .
  ETF holdings are proxies, not authoritative index memberships; verify terms and coverage before implementation.

Live downloads and applicable data-use terms have not been fully verified. Do not enable
automatic retrieval, redistribution or production bootstrap until those checks are complete.
The test fixtures are synthetic and contain no provider data.

```python
from tradeplans.analytics.symbols import fetch_directories
from tradeplans.analytics.symbols import fetch_listed_products
from datetime import date

# Explicit network calls only, subject to applicable provider terms.
nasdaq, other = fetch_directories()
raw = fetch_listed_products(date(2026, 12, 7))
```

Next: validate actual OCC XML schema and coverage, establish symbol mapping,
verify ETF and Cboe download permissions and formats, then implement the
provider registry and persistent cache after #22. The directory footer is a
structural completeness check, not proof that all listings are present.


## Pandas access

```python
from tradeplans.analytics.symbols import fetch_directories, fetch_listings

nasdaq, other = fetch_directories()
nasdaq_df = nasdaq.to_dataframe()
nyse_df = other.to_dataframe().query("exchange == 'N'")

# Alternatively, download both files and return a combined table directly.
listed = fetch_listings()
etfs = listed[listed["etf"]]
```

Each row includes the six Listing fields plus source and timezone-aware as_of.
Exchange codes and original symbols are preserved. Conversion of a Directory
is in-memory only; fetch_listings downloads both files. No database writes.


Catalog files are stored under the selected environment's catalogs/ directory. `tradeplans init --catalogs` or `tradeplans db init --catalogs` downloads missing Nasdaq directories. Ordinary init creates the directory offline. `fetch_listings()` is cache-first; use `refresh=True` to redownload and `offline=True` for cache-only access. Cached files are published after validation. No automatic issuer collection is enabled pending verified URLs and permissions.


Nasdaq stock screener: `symbols.fetch_screener(authorized=True)` caches the full response; `exchange='nyse'`, `'nasdaq'` or `'amex'` selects separate caches. `symbols.refresh_classifications(authorized=True)` joins exact non-ETF directory tickers and upserts company classifications under `nasdaq-screener`. `symbols.list(sector='Technology')` queries the local database. The source's own taxonomy is retained; no SIC/GICS conversion or ETF focus inferred. Retrieval timestamp is not an effective classification date. Truncated responses are rejected. Automated use requires provider permission.


## In-memory research universe

`symbols.universe(authorized=True)` lazily joins the complete listing directories to the stock screener, preserving unmatched listings and ETFs. The parsed table is cached per catalog directory in the process, protected by a lock; callers receive defensive copies. `symbols.list(sector='Technology')`, `symbols.list(etf=True)`, `symbols.list(exchange='nyse')` and `symbols.search('semiconductor')` filter it without SQLite or additional reads. Normalized nullable numeric columns are market_cap, last_price, price_change, percent_change (percentage points), volume and ipo_year. Original screener display values are retained except volume, whose raw representation remains in the cached JSON. `universe(refresh=True, authorized=True)` reloads both sources; failed refresh retains the previous in-memory table. `clear_universe_cache()` discards only process memory. `refresh_classifications()` explicitly persists matched classifications; the legacy list(path=...) argument is accepted but no longer selects a database. ETF investment-focus classifications remain separate. No live quote data is implied.


The stock screener request now includes `download=true` for sector/industry fields. Both a bare JSON array and the table/totalrecords envelope are accepted. A bare array cannot be independently checked for completeness. For manually downloaded all-exchange JSON, use `symbols.import_screener('/path/to/screener-all.json')`; this validates the data, joins cached listing directories offline, publishes the raw file atomically and rebuilds the process cache. A failed validation or join leaves the previous cache intact. No browser cookies are stored or replayed.
