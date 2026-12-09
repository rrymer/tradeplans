import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from tradeplans import conf
from tradeplans.analytics import symbols


class NasdaqScreenerTests(unittest.TestCase):
    def test_cache_and_truncated_refresh(self):
        rows = [{"symbol":"NVDA","name":"NVIDIA","sector":"Technology","industry":"Semiconductors"},
                {"symbol":"JPM","name":"JPMorgan","sector":"Finance","industry":"Major Banks"}]
        def document(total):
            return symbols.Download(symbols.SCREENER_SOURCE, symbols.SCREENER_URL,
                datetime.now(timezone.utc), json.dumps({"data":{"table":{"rows":rows},"totalrecords":total}}).encode())
        with tempfile.TemporaryDirectory() as tmp, patch.object(conf,"ENV_DIR",Path(tmp)):
            with patch.object(symbols,"download") as fetch:
                fetch.return_value = document(2)
                frame = symbols.fetch_screener(authorized=True,fetch=fetch)
                self.assertEqual(frame.symbol.tolist(),["NVDA","JPM"])
                self.assertTrue(frame.as_of.isna().all())
                self.assertEqual(symbols.fetch_screener(offline=True).symbol.tolist(),["NVDA","JPM"])
                fetch.return_value = document(3)
                with self.assertRaises(symbols.SourceError):
                    symbols.fetch_screener(authorized=True,refresh=True,fetch=fetch)
                self.assertEqual(len(symbols.fetch_screener(offline=True)),2)
