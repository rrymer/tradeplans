"""ETF catalog tests with synthetic local data, no providers or broker."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tradeplans.analytics import etfs
from tradeplans.store import database


class ETFTests(unittest.TestCase):
    def test_catalog_focus_and_holdings(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db.sqlite3"
            with patch.object(database,"legacy_db_path",return_value=Path(tmp)/"missing"):
                with etfs.ETFStore(path) as store:
                    store.register("FUND",source="fixture",as_of="2026-12-08",expense_ratio=.001)
                    store.set_focus("FUND",taxonomy="fixture",source="fixture",sector="Retail",as_of="2026-12-08")
                    self.assertEqual(store.list(sector="retail").symbol.tolist(),["FUND"])
                    with self.assertRaises(etfs.ETFError):
                        store.holdings("FUND")
                    store.replace_holdings("FUND",[("ABC",.4),("XYZ",.6)],source="fixture",as_of="2026-12-08")
                    with self.assertRaises(etfs.ETFError):
                        store.replace_holdings("FUND",[],source="fixture",as_of="2026-12-09")
                    self.assertEqual(store.holdings("FUND").symbol.tolist(),["ABC","XYZ"])
                    self.assertEqual(store.get("FUND")["cached_holdings_count"],2)
                    with self.assertRaises(etfs.ETFError):
                        store.holdings("FUND",min_as_of="2026-12-09")
                self.assertEqual(etfs.containing("ABC",path=path).symbol.tolist(),["FUND"])
                self.assertEqual(etfs.containing("ABC",path=path).attrs["covered_funds"],1)
                self.assertEqual(etfs.industries(path=path).sector.tolist(),["Retail"])
