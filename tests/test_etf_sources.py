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
