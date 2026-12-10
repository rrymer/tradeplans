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


    def test_in_memory_universe_and_refresh(self):
        import pandas as pd
        listings = pd.DataFrame({"symbol":["NVDA","JPM","SMH"],
            "name":["NVIDIA Corporation","JPMorgan","VanEck Semiconductor ETF"],
            "exchange":["NASDAQ","N","NASDAQ"],"etf":[False,False,True],
            "source":["Nasdaq Trader"]*3,"as_of":["2026-12-08"]*3})
        screener = pd.DataFrame({"symbol":["NVDA","JPM","SMH"],
            "name":["NVIDIA","JPMorgan","ETF"], "sector":["Technology","Finance","Technology"],
            "industry":["Semiconductors","Major Banks","Semiconductors"],
            "marketCap":["1,000,000","500,000","0"],"lastsale":["$100.50","$50","-"],
            "pctchange":["-1.2%","0.0%","-"],"volume":["1,234","0","-"],
            "source":["Nasdaq Stock Screener"]*3,"taxonomy":["nasdaq-screener"]*3,
            "as_of":[None]*3,"retrieved_at":["2026-12-08"]*3})
        with tempfile.TemporaryDirectory() as tmp, patch.object(conf,"ENV_DIR",Path(tmp)), patch.object(symbols,"fetch_screener",return_value=screener) as get_screen, patch.object(symbols,"fetch_listings",return_value=listings) as get_list:
            self.addCleanup(symbols.clear_universe_cache)
            frame = symbols.universe(authorized=True)
            self.assertEqual(len(frame),3)
            self.assertEqual(frame.attrs["matched_rows"],2)
            self.assertEqual(symbols.list(industry="Semiconductors").symbol.tolist(),["NVDA"])
            self.assertEqual(symbols.list(exchange="nyse").symbol.tolist(),["JPM"])
            self.assertEqual(symbols.search("semiconductor").symbol.tolist(),["SMH"])
            self.assertEqual(symbols.list(etf=True).symbol.tolist(),["SMH"])
            self.assertEqual(symbols.list(sector="technology").market_cap.tolist(),[1000000])
            self.assertEqual(symbols.list(sector="technology").percent_change.tolist(),[-1.2])
            frame.loc[:,"name"] = "corrupted"
            self.assertNotIn("corrupted", symbols.universe().name.tolist())
            get_screen.assert_called_once()
            get_list.assert_called_once()
            get_screen.side_effect = symbols.SourceError("refresh failed")
            with self.assertRaises(symbols.SourceError):
                symbols.universe(authorized=True,refresh=True)
            self.assertEqual(len(symbols.universe()),3)
            with self.assertRaises(ValueError):
                symbols.universe(refresh=True)
            symbols.clear_universe_cache()
            get_screen.side_effect = None
            symbols.universe(authorized=True)
            self.assertEqual(get_screen.call_count,3)
            self.assertEqual(get_list.call_count,2)


    def test_download_projection_and_local_import(self):
        import pandas as pd
        row = {"symbol":"A","name":"Agilent Technologies Inc. Common Stock",
               "lastsale":"$183.94","netchange":"-1.01","pctchange":"-0.546%",
               "volume":"1503787","marketCap":"51857993405.00","country":"United States",
               "ipoyear":"1999","industry":"Biotechnology: Laboratory Analytical Instruments",
               "sector":"Industrials","url":"/market-activity/stocks/a"}
        listing = pd.DataFrame({"symbol":["A"],"name":[row["name"]],"etf":[False],
                               "exchange":["N"],"source":["Nasdaq Trader"],"as_of":["2026-12-08"]})
        with tempfile.TemporaryDirectory() as tmp, patch.object(conf,"ENV_DIR",Path(tmp)), patch.object(symbols,"fetch_listings",return_value=listing):
            self.addCleanup(symbols.clear_universe_cache)
            source = Path(tmp)/"download.json"
            source.write_text(json.dumps([row]))
            frame = symbols.import_screener(source)
            self.assertEqual(frame.market_cap.tolist(),[51857993405.0])
            self.assertEqual(symbols.list(sector="Industrials").symbol.tolist(),["A"])
            self.assertIsNone(frame.attrs["screener_reported_total"])
            source.write_text(json.dumps([{"symbol":"A","name":"Agilent"}]))
            with self.assertRaises(symbols.SourceError):
                symbols.import_screener(source)
            self.assertEqual(symbols.universe().symbol.tolist(),["A"])
            symbols.clear_universe_cache()
            self.assertEqual(symbols.universe(offline=True).symbol.tolist(),["A"])


    def test_download_envelopes(self):
        row = {"symbol":"A","name":"Agilent","sector":"Industrials","industry":"Laboratory Instruments"}
        for payload in ({"data":{"rows":[row]}}, {"data":[row]},
                        {"data":{"rows":[row],"totalrecords":1}}):
            with self.subTest(payload=payload):
                doc = symbols.Download(symbols.SCREENER_SOURCE,symbols.SCREENER_URL,
                    datetime.now(timezone.utc),json.dumps(payload).encode())
                self.assertEqual(symbols.parse_screener(doc).symbol.tolist(),["A"])
        doc = symbols.Download(symbols.SCREENER_SOURCE,symbols.SCREENER_URL,
            datetime.now(timezone.utc),json.dumps({"data":{"rows":[row],"totalrecords":2}}).encode())
        with self.assertRaises(symbols.SourceError):
            symbols.parse_screener(doc)
