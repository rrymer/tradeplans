"""Credential-free persistent OHLCV history tests."""
import tempfile
import unittest
from pathlib import Path
from contextlib import closing, redirect_stdout
from importlib.resources import files
import io
import json
import sqlite3
from unittest.mock import patch
from tradeplans.analytics import timeseries, watchlists
from tradeplans.store import database
from tradeplans.brokers.schwab.api import SchwabAPIError
from tradeplans.cli.dispatcher import dispatch
from tradeplans.cli.parser import build_parser


def response(symbol, close=11, stamp=1700000000000):
    return {"symbol":symbol,"candles":[dict(datetime=stamp,open=10,high=12,low=9,close=close,volume=100)]}


class TimeSeriesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/"db.sqlite3"
        p = patch.object(database,"legacy_db_path",return_value=self.path.parent/"missing")
        p.start()
        self.addCleanup(p.stop)

    def test_population_and_incremental(self):
        watchlists.create("chips",symbols=["NVDA","AMD"],path=self.path)
        watchlists.create("other",symbols=["NVDA"],path=self.path)
        with patch.object(timeseries,"get_price_history",side_effect=lambda symbol,**kw:response(symbol)) as loader:
            result = timeseries.populate(["NVDA"],watchlist="chips",path=self.path,delay=0)
            self.assertEqual(result.status.tolist(),["loaded","loaded"])
            self.assertEqual(loader.call_count,2)
            timeseries.populate(watchlist="other",incremental=True,path=self.path,delay=0)
            self.assertEqual(loader.call_args.kwargs["start"],1700000000000)
        self.assertEqual(len(timeseries.get(watchlist="chips",path=self.path)),2)
        self.assertEqual(timeseries.status("NVDA",path=self.path)["count"].tolist(),[1])
        timeseries.populate("NVDA",path=self.path,delay=0,history_loader=lambda symbol,**kw:response(symbol,close=12))
        self.assertEqual(timeseries.get("NVDA",path=self.path).close.tolist(),[12])
        timeseries.populate("NVDA",frequency="5m",path=self.path,delay=0,history_loader=lambda symbol,**kw:response(symbol))
        self.assertEqual(len(timeseries.get("NVDA",frequency="5m",path=self.path)),1)
        self.assertEqual(timeseries.get("NVDA",path=self.path).close.tolist(),[12])
        self.assertEqual(str(timeseries.get("NVDA",path=self.path).datetime.dt.tz),"UTC")

    def test_failure_preserves_history_and_continues(self):
        timeseries.populate("NVDA",path=self.path,delay=0,history_loader=lambda symbol,**kw:response(symbol))
        def fail(symbol,**kw):
            if symbol == "NVDA":
                raise SchwabAPIError("unavailable")
            return response(symbol)
        result = timeseries.populate(["NVDA","SPY"],path=self.path,delay=0,history_loader=fail)
        self.assertEqual(result.status.tolist(),["failed","loaded"])
        self.assertEqual(len(timeseries.get("NVDA",path=self.path)),1)
        status = timeseries.status("NVDA",path=self.path).iloc[0]
        self.assertEqual(status.status,"failed")
        self.assertIsNotNone(status.last_success)
        result = timeseries.populate("NVDA",path=self.path,delay=0,history_loader=lambda symbol,**kw:response("OTHER"))
        self.assertEqual(result.status.tolist(),["failed"])
        self.assertEqual(len(timeseries.get("NVDA",path=self.path)),1)

    def test_migrate_v4_and_backup(self):
        root = files("tradeplans.store").joinpath("schema","migrations")
        with closing(sqlite3.connect(self.path)) as conn:
            for name in ("001_initial.sql","002_execution.sql","003_watchlists.sql","004_etfs.sql"):
                conn.executescript(root.joinpath(name).read_text())
            conn.execute("PRAGMA user_version=4")
            conn.execute("INSERT INTO instruments(symbol,asset_type) VALUES ('NVDA','EQUITY')")
            conn.commit()
        self.assertEqual(database.migrate(self.path),database.SCHEMA_VERSION)
        timeseries.populate("NVDA",path=self.path,delay=0,history_loader=lambda symbol,**kw:response(symbol))
        copy = database.backup(self.path.parent/"copy.sqlite3",source=self.path)
        self.assertEqual(len(timeseries.get("NVDA",path=copy)),1)

    def test_cli(self):
        from tradeplans import conf
        with patch.object(conf,"DB_PATH",str(self.path)), patch.object(timeseries,"get_price_history",side_effect=lambda symbol,**kw:response(symbol)):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(dispatch(build_parser().parse_args(["timeseries","populate","NVDA","--json"])),0)
            self.assertEqual(json.loads(output.getvalue())[0]["status"],"loaded")
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(dispatch(build_parser().parse_args(["timeseries","get","NVDA","--json"])),0)
            self.assertEqual(json.loads(output.getvalue())[0]["symbol"],"NVDA")
