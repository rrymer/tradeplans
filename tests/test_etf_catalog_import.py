"""Catalog ingestion tests using synthetic benchmark records."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import pandas as pd
from tradeplans.analytics import etfs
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
            with self.assertRaises(etfs.ETFError):
                etfs.holdings("XLF",path=path)
            bad = frame.copy()
            bad.loc[2,"Gross Expense Ratio"] = "bad"
            with self.assertRaises(etfs.ETFError):
                etfs.import_catalog(bad,provider="spdr",path=path)
            self.assertEqual(etfs.list(path=path).symbol.tolist(),["OTHER","XLF","XRT"])
