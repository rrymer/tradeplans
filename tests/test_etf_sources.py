"""Synthetic issuer file tests; no remote requests."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from tradeplans.analytics import etfs
from tradeplans.analytics.symbols import SourceError


class IssuerTests(unittest.TestCase):
    def test_ishares_market_weight_and_derivatives(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "holdings.csv"
            file.write_text('Fund Holdings as of,"Dec 07, 2026"\nTicker,Asset Class,Notional Weight,Market Weight\nABC,Equity,55,50\nSWAP,Swap,-100,-2\n')
            frame = etfs.fetch_holdings("IVV", provider="ishares", file=file)
            self.assertEqual(frame.weight.tolist(), [.5, -.02])
            self.assertEqual(frame.as_of.iloc[0], "2026-12-07")
            with self.assertRaises(SourceError):
                etfs.fetch_holdings("IVV", provider="ishares", file=file, as_of="2026-12-08")

    def test_remote_opt_in(self):
        fetch = Mock()
        with self.assertRaises(SourceError):
            etfs.fetch_holdings("IVV", provider="ishares", fetch=fetch)
        fetch.assert_not_called()

    def test_explicit_csv_mapping(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "holdings.csv"
            file.write_text("Symbol,Percent,Kind\nABC,50,Equity\n")
            for provider in ("spdr", "direxion"):
                frame = etfs.fetch_holdings("FUND", provider=provider, file=file,
                    as_of="2026-12-07", symbol_column="Symbol", weight_column="Percent",
                    asset_class_column="Kind")
                self.assertEqual(frame.weight.tolist(), [.5])

    def test_missing_weights_preserved_and_invalid_values_rejected(self):
        import pandas as pd
        from tradeplans.analytics.etf_sources import _percent
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "holdings.csv"
            file.write_text('Fund Holdings as of,"Dec 07, 2026"\nTicker,Asset Class,Market Weight\nABC,Equity,50\nXYZ,Equity,-\nSWAP,Swap,-2\nZERO,Equity,0\n')
            frame = etfs.fetch_holdings("IVV", provider="ishares", file=file)
            self.assertTrue(pd.isna(frame.loc[1, "weight"]))
            self.assertEqual(frame.loc[2, "weight"], -.02)
            self.assertEqual(frame.loc[3, "weight"], 0)
            self.assertEqual(frame.loc[1, "Market Weight"], "-")
            path = Path(tmp) / "cache.sqlite3"
            from tradeplans.store import database
            from unittest.mock import patch
            with patch.object(database, "legacy_db_path", return_value=Path(tmp)/"missing"):
                with etfs.ETFStore(path) as store:
                    store.register("IVV",source="fixture",as_of="2026-12-07")
                etfs.refresh("IVV",provider="ishares",file=file,path=path,
                             complete=True,symbol_map={"ABC":"ABC","XYZ":"XYZ","ZERO":"ZERO"})
                cached = etfs.holdings("IVV",path=path).set_index("symbol")
                self.assertTrue(pd.isna(cached.loc["XYZ","weight"]))
                self.assertEqual(cached.loc["ZERO","weight"],0)
                self.assertNotIn("SWAP",cached.index)
        for value in ("garbage", "inf", "nan", "1-2"):
            with self.subTest(value=value), self.assertRaises(SourceError):
                _percent(value)
