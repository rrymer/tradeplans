"""Catalog ingestion tests using synthetic benchmark records."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import pandas as pd
from tradeplans.analytics import etfs
from tradeplans.analytics.symbols import SourceError
from tradeplans.store import database


class CatalogImportTests(unittest.TestCase):
    def test_focus_queries_and_idempotent_import(self):
        frame = pd.DataFrame([
            {"symbol":"XRT","name":"Retail fund","source":"State Street","as_of":"2026-12-07",
             "Primary Index":"S&P Retail Select Industry Index","Gross Expense Ratio":"0.35%"},
            {"symbol":"XLF","name":"Financial fund","source":"State Street","as_of":"2026-12-07",
             "Primary Index":"Financial Select Sector Index","Gross Expense Ratio":"0.08%"},
            {"symbol":"OTHER","name":"Retail in name only","source":"State Street","as_of":"2026-12-07",
             "Primary Index":"Unknown Index","Gross Expense Ratio":"-"},
        ])
        with tempfile.TemporaryDirectory() as tmp, patch.object(database, "legacy_db_path", return_value=Path(tmp)/"missing"):
            path = Path(tmp)/"db.sqlite3"
            for _ in range(2):
                self.assertEqual(etfs.import_catalog(frame,provider="spdr",path=path)["classified"],2)
            self.assertEqual(etfs.list(industry="Retail",path=path).symbol.tolist(),["XRT"])
            self.assertEqual(etfs.list(sector="Financials",path=path).symbol.tolist(),["XLF"])
            self.assertEqual(etfs.get("XLF",path=path)["expense_ratio"],.0008)
            self.assertEqual(len(etfs.industries(path=path)),2)
            self.assertEqual(etfs.get("OTHER",path=path)["focus"],[])
            with patch.object(etfs, "_eligible_listings", side_effect=SourceError("Offline catalog miss: nasdaqlisted.txt")) as listings:
                with self.assertRaisesRegex(etfs.ETFError, "Offline catalog miss") as caught:
                    etfs.holdings("XLF",path=path)
                self.assertIsInstance(caught.exception.__cause__, SourceError)
                listings.assert_called_once_with(offline=True)
            bad = frame.copy()
            bad.loc[2,"Gross Expense Ratio"] = "bad"
            with self.assertRaises(etfs.ETFError):
                etfs.import_catalog(bad,provider="spdr",path=path)
            self.assertEqual(etfs.list(path=path).symbol.tolist(),["OTHER","XLF","XRT"])

    def test_classification_argument_validation(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(database, "legacy_db_path", return_value=Path(tmp)/"missing"):
            path = Path(tmp)/"db.sqlite3"
            with etfs.ETFStore(path) as store:
                with self.assertRaises(etfs.ETFError):
                    store.list(industry="Retail")
                store.register("XRT", source="fixture", as_of="2026-12-07")
                store.register("XLK", source="fixture", as_of="2026-12-07")
                store.set_focus("XRT", taxonomy="fixture", source="fixture",
                                sector="Consumer Discretionary", industry="Retail", as_of="2026-12-07")
                store.set_focus("XLK", taxonomy="fixture", source="fixture",
                                sector="Information Technology", as_of="2026-12-07")
                with self.assertRaisesRegex(ValueError, "Use sector=") as caught:
                    store.list(industry="Information Technology")
                self.assertIs(type(caught.exception), ValueError)
                with self.assertRaisesRegex(ValueError, "Unknown industry") as caught:
                    store.list(industry="Communications")
                self.assertIs(type(caught.exception), ValueError)
                with self.assertRaises(ValueError) as caught:
                    store.list(industry="")
                self.assertIs(type(caught.exception), ValueError)
                self.assertEqual(store.list(industry=" retail ").symbol.tolist(), ["XRT"])
                self.assertTrue(store.list(industry="Retail", sector="Information Technology").empty)
