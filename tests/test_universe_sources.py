"""Offline reference-source tests using synthetic directory fixtures."""
import unittest
from datetime import date, datetime, timezone
from unittest.mock import Mock
import requests

from tradeplans.analytics.symbols import Download, SourceError, download
from tradeplans.analytics.symbols import parse_directory, fetch_directories, fetch_listings
from tradeplans.analytics.symbols import fetch_listed_products

NASDAQ = ("Symbol|Security Name|Market Category|Test Issue|ETF\n"
          "ABC|Example Corp|Q|N|N\n"
          "TEST|Test issue|Q|Y|N\n"
          "File Creation Time: 1208202614:30||||\n")
OTHER = ("ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol\n"
         "ABC.A|Example Fund|N|ABC.A|Y|100|N|ABC.A\n"
         "File Creation Time: 1208202614:30||||||\n")


def doc(content):
    return Download("fixture", "https://example.test", datetime.now(timezone.utc),
                    content.encode())


class ReferenceSourcesTests(unittest.TestCase):
    def test_listing_files_and_test_exclusion(self):
        nasdaq, other = fetch_directories(fetch=Mock(side_effect=[doc(NASDAQ), doc(OTHER)]))
        self.assertEqual([x.symbol for x in nasdaq.listings], ["ABC"])
        self.assertEqual(nasdaq.as_of.date(), date(2026, 12, 8))
        self.assertTrue(other.listings[0].etf)
        self.assertEqual(other.listings[0].provider_symbol, "ABC.A")

    def test_listing_dataframes(self):
        import pandas as pd
        fetch = Mock(side_effect=[doc(NASDAQ), doc(OTHER)])
        nasdaq, other = fetch_directories(fetch=fetch)
        frame = other.to_dataframe()
        self.assertIsInstance(frame, pd.DataFrame)
        self.assertEqual(list(frame.columns), ["symbol", "name", "exchange", "etf",
                         "provider_symbol", "alternate_symbol", "source", "as_of"])
        self.assertEqual(frame.loc[0, "symbol"], "ABC.A")
        self.assertEqual(frame.loc[0, "exchange"], "N")
        self.assertEqual(frame.loc[0, "as_of"], pd.Timestamp(other.as_of))
        self.assertEqual(frame["etf"].dtype, bool)
        frame.loc[0, "symbol"] = "changed"
        self.assertEqual(other.to_dataframe().loc[0, "symbol"], "ABC.A")
        self.assertEqual(fetch.call_count, 2)
        combined = fetch_listings(fetch=Mock(side_effect=[doc(NASDAQ), doc(OTHER)]))
        self.assertEqual(combined["symbol"].tolist(), ["ABC", "ABC.A"])
        self.assertEqual(combined["exchange"].tolist(), ["NASDAQ", "N"])
        self.assertEqual(combined.index.tolist(), [0, 1])
        self.assertEqual(combined[combined["etf"]]["symbol"].tolist(), ["ABC.A"])

    def test_incomplete_and_empty_directories_rejected(self):
        for value in (NASDAQ.split("File Creation")[0],
                      NASDAQ.replace("ABC|Example Corp|Q|N|N\n", ""),
                      NASDAQ.replace("ABC|Example Corp|Q|N|N", "ABC|Example Corp")):
            with self.subTest(value=value), self.assertRaises(SourceError):
                parse_directory(doc(value), "nasdaqlisted.txt")

    def test_footer_metadata_width_and_validation(self):
        for suffix in ("", "||||||", "|||||||"):
            with self.subTest(suffix=suffix):
                value = OTHER.split("File Creation Time:")[0] + "File Creation Time: 1208202614:30" + suffix + "\n"
                self.assertEqual(len(parse_directory(doc(value), "otherlisted.txt").listings), 1)
        for value in (OTHER.replace("||||||", "|unexpected|"),
                      OTHER.replace("1208202614:30", "invalid"),
                      OTHER.replace("|Y|100|N|", "|Y|N|")):
            with self.subTest(value=value), self.assertRaises(SourceError):
                parse_directory(doc(value), "otherlisted.txt")

    def test_occ_explicit_date(self):
        fetch = Mock(return_value=doc("<products/>"))
        fetch_listed_products(date(2026, 12, 7), fetch=fetch)
        self.assertEqual(fetch.call_args.kwargs["params"],
                         {"reportDate": "20261207", "format": "xml"})

    def test_transport_failures_and_bounds(self):
        get = Mock(side_effect=requests.Timeout())
        with self.assertRaises(SourceError):
            download("fixture", "https://example.test", get=get)
        response = Mock(url="https://example.test", headers={})
        response.iter_content.return_value = [b"abc", b"def"]
        get = Mock()
        get.return_value.__enter__ = Mock(return_value=response)
        get.return_value.__exit__ = Mock(return_value=False)
        with self.assertRaises(SourceError):
            download("fixture", "https://example.test", get=get, max_bytes=5)
        response.iter_content.return_value = [b"<!DOCTYPE html>"]
        with self.assertRaises(SourceError):
            download("fixture", "https://example.test", get=get)
        response.iter_content.return_value = [b"data"]
        self.assertEqual(download("fixture", "https://example.test", get=get).content,
                         b"data")
