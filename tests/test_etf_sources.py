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

    def test_catalog_duplicate_metadata_headers(self):
        from tradeplans.analytics.etf_sources import _table
        rows = [
            ["Ticker", "Fund Name", "", "", "Return", "Return", "Return.2"],
            ["ABC", "Example Fund", "", "", "1", "2", "3"],
        ]
        frame, _ = _table(rows, symbol_column="Ticker", name_column="Fund Name",
                          allow_duplicate_metadata=True)
        self.assertTrue(frame.columns.is_unique)
        self.assertEqual(frame.loc[0, "Ticker"], "ABC")
        self.assertEqual(frame.loc[0, "Return"], "1")
        self.assertEqual(frame.loc[0, "Return.3"], "2")
        self.assertEqual(frame.loc[0, "Return.2"], "3")
        self.assertEqual(frame.shape, (1, 7))
        for header in (["Ticker", "Ticker", "Fund Name"],
                       ["Ticker", "Fund Name", "Fund Name"]):
            with self.assertRaisesRegex(SourceError, "Duplicate required"):
                _table([header, ["ABC", "ABC", "Example"]], symbol_column="Ticker",
                       name_column="Fund Name", allow_duplicate_metadata=True)

    def test_catalog_duplicate_headers_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "catalog.csv"
            file.write_text("Ticker,Fund Name,,,Return,Return\nABC,Example,,,1,2\n")
            frame = etfs.fetch_catalog(provider="spdr", file=file, as_of="2026-12-08", name_column="Fund Name")
            self.assertEqual(frame.symbol.tolist(), ["ABC"])
            self.assertEqual(frame.name.tolist(), ["Example"])
            self.assertEqual(frame["Return.2"].tolist(), ["2"])

    def test_spdr_two_level_workbook_header(self):
        from tradeplans.analytics.etf_sources import _spdr_catalog_rows, _table
        rows = [
            ["Disclaimer"],
            ["As of**", "Ticker", "Name", "Total Returns (Cumulative)", "",
             "Total Returns (Annualized)", "", "Primary Index"],
            ["", "", "", "1 Month", "YTD", "1 Year", "3 Year", ""],
            ["Dec 07 2026", "GLD®", "Example Gold", "-2%", "3%", "4%", "5%", "Gold"],
        ]
        frame, _ = _table(_spdr_catalog_rows(rows), symbol_column="Ticker",
                          name_column="Name", allow_duplicate_metadata=True)
        self.assertEqual(frame.shape, (1, 8))
        self.assertEqual(frame["Total Returns (Cumulative) / YTD"].tolist(), ["3%"])
        self.assertEqual(frame["Total Returns (Annualized) / 3 Year"].tolist(), ["5%"])
        with tempfile.TemporaryDirectory() as tmp:
            import csv
            file = Path(tmp) / "products.csv"
            with file.open("w", encoding="utf-8", newline="") as stream:
                csv.writer(stream).writerows(rows)
            catalog = etfs.fetch_catalog(provider="spdr", file=file)
            self.assertEqual(catalog.symbol.tolist(), ["GLD"])
            self.assertEqual(catalog.provider_symbol.tolist(), ["GLD®"])
            self.assertEqual(catalog.as_of.tolist(), ["2026-12-07"])
            with self.assertRaisesRegex(SourceError, "Catalog report date differs"):
                etfs.fetch_catalog(provider="spdr", file=file, as_of="2026-12-08")

    def test_ishares_catalog_json_cache(self):
        import json
        from datetime import datetime, timezone
        from unittest.mock import patch
        from tradeplans import conf
        from tradeplans.analytics.etf_sources import CATALOG_URLS
        from tradeplans.analytics.symbols import Download
        payload = {"123": {"productType": "ISHARES_FUND_DATA",
            "productView": ["etf"], "localExchangeTicker": "ABC",
            "fundName": "Example ETF", "aladdinAssetClass": "Equity",
            "ter": {"d": "0.03%", "r": 0.03},
            "navAmountAsOf": {"d": "Dec 07, 2026", "r": 20261207}},
            "456": {"productType": "ISHARES_FUND_DATA", "productView": ["mutual"]}}
        with tempfile.TemporaryDirectory() as tmp, patch.object(conf, "ENV_DIR", Path(tmp)):
            fetch = Mock(return_value=Download("iShares", CATALOG_URLS["ishares"],
                         datetime.now(timezone.utc), json.dumps(payload).encode()))
            frame = etfs.fetch_catalog(provider="ishares", authorized=True, fetch=fetch)
            self.assertEqual(frame.symbol.tolist(), ["ABC"])
            self.assertEqual(frame.provider_product_id.tolist(), ["123"])
            self.assertEqual(frame.ter_raw.tolist(), [.03])
            self.assertTrue(frame.as_of.isna().all())
            self.assertEqual(frame.navAmountAsOf_raw.tolist(), [20261207])
            cached = etfs.fetch_catalog(provider="ishares", offline=True)
            self.assertEqual(cached.symbol.tolist(), ["ABC"])
            fetch.assert_called_once_with("iShares", CATALOG_URLS["ishares"])
            fetch.return_value = Download("iShares", CATALOG_URLS["ishares"],
                         datetime.now(timezone.utc), b"{}")
            with self.assertRaises(SourceError):
                etfs.fetch_catalog(provider="ishares", authorized=True, refresh=True, fetch=fetch)
            self.assertEqual(etfs.fetch_catalog(provider="ishares", offline=True).symbol.tolist(), ["ABC"])

    def test_spdr_holdings_report_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "holdings.csv"
            file.write_text("Fund Name:,Example Fund\nTicker Symbol:,XLF\nHoldings:,As of 08-Dec-2026\n\nName,Ticker,Identifier,SEDOL,Weight,Sector,Shares Held,Local Currency\nExample Bank,ABC,123456789,1234567,13.533493,-,100,USD\n")
            frame = etfs.fetch_holdings("XLF", provider="spdr", file=file)
            self.assertAlmostEqual(frame.weight.iloc[0], .13533493)
            self.assertEqual(frame.as_of.iloc[0], "2026-12-08")
            self.assertEqual(frame.provider_symbol.iloc[0], "ABC")
            with self.assertRaisesRegex(SourceError, "ticker mismatch"):
                etfs.fetch_holdings("XLK", provider="spdr", file=file)
