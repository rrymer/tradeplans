"""Bulk ETF holdings ingestion with isolated SQLite and mocked sources."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import pandas as pd
from tradeplans.analytics import etfs
from tradeplans.analytics.symbols import SourceError
from tradeplans.store import database


class BulkHoldingsTests(unittest.TestCase):
    def test_bulk_cache_resume_and_failures(self):
        def report(symbol, **kwargs):
            if symbol == "XRT":
                raise SourceError("fixture unavailable")
            return pd.DataFrame({"provider_symbol":["NVDA","CASH"],
                "Local Currency":["USD","USD"], "Identifier":["123456789","-"],
                "weight":[.1,.01], "as_of":["2026-12-08","2026-12-08"]})
        with tempfile.TemporaryDirectory() as tmp, patch.object(database, "legacy_db_path", return_value=Path(tmp)/"missing"), patch.object(etfs, "_bootstrap_catalog"), patch.object(etfs, "_eligible_listings", return_value={"NVDA"}) as listings, patch.object(etfs, "fetch_holdings", side_effect=report) as fetch:
            path = Path(tmp)/"db.sqlite3"
            with etfs.ETFStore(path) as store:
                for symbol in ("XLK","XLF","XRT"):
                    store.register(symbol, source="State Street", as_of="2026-12-07")
                store.replace_holdings("XLF", [("JPM",.1)], source="fixture", as_of="2026-12-07")
            progress = []
            result = etfs.refresh_all_holdings(path=path, authorized=True, delay=0,
                                              progress=progress.append)
            self.assertEqual(result.attrs["summary"], {"loaded":1,"cached":1,"failed":1})
            self.assertEqual(len(progress),3)
            self.assertEqual(listings.call_count,1)
            self.assertEqual(fetch.call_count,2)
            self.assertEqual(etfs.containing("NVDA",path=path).symbol.tolist(),["XLK"])
            fetch.reset_mock()
            result = etfs.refresh_all_holdings(path=path, authorized=True, delay=0)
            self.assertEqual(result.attrs["summary"], {"loaded":0,"cached":2,"failed":1})
            self.assertEqual(fetch.call_count,1)
            fetch.side_effect = SourceError("refresh failed")
            result = etfs.refresh_all_holdings(path=path, authorized=True, refresh=True,
                                               symbols=["XLK"], delay=0)
            self.assertEqual(result.status.tolist(),["failed"])
            self.assertEqual(result.holdings_count.tolist(),[1])
            self.assertEqual(etfs.containing("NVDA",path=path).symbol.tolist(),["XLK"])
            with self.assertRaises(ValueError):
                etfs.refresh_all_holdings(path=path, refresh=True)
            with self.assertRaises(ValueError):
                etfs.refresh_all_holdings(path=path, symbols=["UNKNOWN"])

    def test_offline_uses_cached_sources_only(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(database, "legacy_db_path", return_value=Path(tmp)/"missing"), patch.object(etfs, "_bootstrap_catalog"), patch.object(etfs, "_eligible_listings", return_value={"NVDA"}) as listings, patch.object(etfs, "fetch_holdings", side_effect=SourceError("Offline catalog miss")) as fetch:
            path = Path(tmp)/"db.sqlite3"
            with etfs.ETFStore(path) as store:
                store.register("XLK",source="State Street",as_of="2026-12-07")
            result = etfs.refresh_all_holdings(path=path, delay=0)
            self.assertEqual(result.status.tolist(),["failed"])
            listings.assert_called_once_with(offline=True)
            self.assertTrue(fetch.call_args.kwargs["offline"])
