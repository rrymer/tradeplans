# Local watchlists

Watchlists are durable SQLite memberships independent of broker positions. User lists support equities (including ETFs); system lists are read-only through this API. No Schwab calls.

```python
from tradeplans.analytics import watchlists, symbols
watchlists.create("chips", symbols=["NVDA", "AMD"])
watchlists.add("chips", "AVGO")
watchlists.get("chips")
watchlists.remove("chips", "AMD")
watchlists.list(kind="user")
# Optional durable classification import before classification queries:
symbols.refresh_classifications()
watchlists.get("chips", industry="Semiconductors")
watchlists.group("chips", taxonomy="nasdaq-screener", source="Nasdaq Stock Screener")
```

CLI: `tradeplans watchlist list|show|create|add|remove|delete|import|export|group`. The plural alias works too. All commands accept --json. Show accepts --sector, --industry, --taxonomy and --source. Group requires taxonomy and source, with --by sector or industry. Unknown classifications are retained in an unclassified group. Multiple classifications produce multiple rows in show; choose a taxonomy and source for unique membership counts.

CSV import requires a symbol header; optional asset_type, name, exchange, weight. Weights are fractions, blank means unknown. Import creates or merges a user list atomically; duplicates preserve existing membership and weight. Export writes one row per member, refuses to overwrite an existing file, and does not transfer classification or system ownership metadata. Deletion removes membership, not instrument identities. All state uses the configured SQLite database and standard backups.

No schema migration: schema v4 already contains the required relations.
