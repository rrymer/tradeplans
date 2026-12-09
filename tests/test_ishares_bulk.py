import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import pandas as pd
from tradeplans.analytics import etfs
from tradeplans.analytics.etf_sources import ishares_holdings_url
from tradeplans.analytics.symbols import SourceError
from tradeplans.store import database


class ISharesBulkTests(unittest.TestCase):
    def test_product_url(self):
        row = {"provider_product_id":"239726", "productPageUrl":"/us/products/239726/example"}
        self.assertEqual(ishares_holdings_url(row), "https://www.ishares.com/us/products/239726/example/latest-holdings.csv")
        with self.assertRaises(SourceError):
            ishares_holdings_url(dict(row, productPageUrl="https://example.com/us/products/239726/example"))

    def test_bulk_from_undated_catalog(self):
        catalog = pd.DataFrame([{"symbol":"IVV","name":"Example ETF","provider_product_id":"239726","productPageUrl":"/us/products/239726/example","as_of":None}])
        report = pd.DataFrame({"provider_symbol":["NVDA","NVDA","ABC"],"asset_class":["Equity","Swap","Equity"],"ISIN":["US123","US123","CA123"],"weight":[.08,.5,.1],"as_of":["2026-12-08"]*3})
        with tempfile.TemporaryDirectory() as tmp, patch.object(database,"legacy_db_path",return_value=Path(tmp)/"missing"), patch.object(etfs,"fetch_catalog",return_value=catalog), patch.object(etfs,"fetch_holdings",return_value=report) as fetch, patch.object(etfs,"_eligible_listings",return_value={"NVDA","ABC"}):
            path = Path(tmp)/"db.sqlite3"
            result = etfs.refresh_all_holdings(provider="ishares",authorized=True,path=path,delay=0)
            self.assertEqual(result.status.tolist(),["loaded"])
            self.assertEqual(result.excluded_rows.tolist(),[2])
            self.assertEqual(etfs.containing("NVDA",path=path).symbol.tolist(),["IVV"])
            self.assertEqual(etfs.containing("NVDA",path=path).weight.tolist(),[.08])
            self.assertEqual(etfs.refresh_all_holdings(provider="ishares",authorized=True,path=path,delay=0).status.tolist(),["cached"])
            self.assertEqual(fetch.call_count,1)
