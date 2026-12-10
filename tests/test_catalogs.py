"""Environment-local catalog caching tests."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
from tradeplans import conf
from tradeplans.analytics import symbols, etf_sources
from tradeplans.analytics.catalogs import catalog_dir
from tests.test_universe_sources import NASDAQ, OTHER, doc


class CatalogTests(unittest.TestCase):
    def test_nasdaq_cache_and_failed_refresh(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(conf, "ENV_DIR", Path(tmp)):
            fake = Mock(side_effect=[doc(NASDAQ), doc(OTHER)])
            # Default arguments are bound at definition; pass patched transport explicitly.
            with patch.object(symbols, "download", fake):
                symbols.fetch_directories(fetch=fake)
                self.assertTrue((catalog_dir() / "nasdaq" / "nasdaqlisted.txt").exists())
                symbols.fetch_directories(fetch=fake, offline=True)
                self.assertEqual(fake.call_count, 2)
                fake.side_effect = [doc(NASDAQ), doc("bad")]
                with self.assertRaises(symbols.SourceError):
                    symbols.fetch_directories(fetch=fake, refresh=True)
                self.assertEqual(len(symbols.fetch_directories(fetch=fake, offline=True)), 2)

    def test_issuer_cache(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(conf, "ENV_DIR", Path(tmp)):
            payload = 'Fund Holdings as of,"Dec 07, 2026"\nTicker,Asset Class,Market Weight\nABC,Equity,50\n'
            fake = Mock(return_value=doc(payload))
            first = etf_sources.fetch_holdings("IVV", provider="ishares", authorized=True, fetch=fake)
            second = etf_sources.fetch_holdings("IVV", provider="ishares", offline=True, fetch=fake)
            self.assertEqual(first.weight.tolist(), second.weight.tolist())
            self.assertEqual(fake.call_count, 1)
            fake.return_value = doc("bad")
            with self.assertRaises(symbols.SourceError):
                etf_sources.fetch_holdings("IVV", provider="ishares", authorized=True, refresh=True, fetch=fake)
            self.assertEqual(etf_sources.fetch_holdings("IVV", provider="ishares", offline=True).weight.tolist(), [.5])
