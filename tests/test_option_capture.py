"""Offline chain capture and optional historical observation tests."""
import io
import json
import tempfile
import unittest
from pathlib import Path
from contextlib import redirect_stdout
from unittest.mock import patch

from tradeplans.analytics import options
from tradeplans.store import database
from tradeplans.brokers.schwab.api import SchwabAPIError
from tradeplans.cli.dispatcher import dispatch
from tradeplans.cli.parser import build_parser


def chain(price=10):
    row = dict(symbol="SPXW  270115P06000000",putCall="PUT",expirationDate="2027-01-15T21:00:00Z",
               strikePrice=6000,optionRoot="SPXW",bid=price,askPrice=price+2,mark=price+1,
               delta=-.3,gamma=.01,theta=-999,vega="NaN",rho=0,volatility=20,
               totalVolume=0,openInterest=10,quoteTimeInLong=1800000000000,multiplier=100,
               optionDeliverablesList=[],inTheMoney=False)
    return dict(symbol="$SPX",status="SUCCESS",strategy="SINGLE",isDelayed=False,
                underlyingPrice=6100,underlying={"symbol":"$SPX","bid":6099,"ask":6101},
                callExpDateMap={},putExpDateMap={"2027-01-15:30":{"6000.0":[row]}},numberOfContracts=1)


class OptionCaptureTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/"db.sqlite3"
        p = patch.object(database,"legacy_db_path",return_value=self.path.parent/"missing")
        p.start()
        self.addCleanup(p.stop)

    def test_capture_and_archive(self):
        with patch.object(options,"get_option_chain",return_value=chain()) as loader:
            first = options.populate("SPX",path=self.path)
            loader.assert_called_once_with("$SPX",contract_type="ALL",from_date=None,to_date=None,
                                           strike_count=None,include_underlying_quote=True)
        self.assertEqual(first.bid.tolist(),[10])
        self.assertEqual(len(options.contracts("SPX",path=self.path)),1)
        self.assertTrue(options.observations("SPX",path=self.path).empty)
        self.assertEqual(options.snapshots("SPX",path=self.path).observation_count.tolist(),[0])
        for price in (11,12):
            options.populate("SPX",cache=True,path=self.path,chain_loader=lambda *a,**kw:chain(price))
        history = options.observations("SPX",path=self.path)
        self.assertEqual(history.bid.tolist(),[11,12])
        self.assertEqual(history.implied_volatility.tolist(),[20,20])
        self.assertTrue(history.theta.isna().all())
        self.assertTrue(history.vega.isna().all())
        self.assertEqual(history.rho.tolist(),[0,0])
        self.assertEqual(history.volume.tolist(),[0,0])
        self.assertEqual(len(options.contracts("SPX",path=self.path)),1)
        self.assertEqual(options.snapshots("SPX",path=self.path).observation_count.tolist(),[0,1,1])

    def test_failure_atomicity(self):
        options.populate("SPX",cache=True,path=self.path,chain_loader=lambda *a,**kw:chain())
        bad = chain()
        bad["numberOfContracts"] = 2
        with self.assertRaises(options.OptionHistoryError):
            options.populate("SPX",cache=True,path=self.path,chain_loader=lambda *a,**kw:bad)
        bad = chain()
        bad["putExpDateMap"]["2027-01-15:30"]["6000.0"][0]["symbol"] = "NEW"
        bad["putExpDateMap"]["2027-01-15:30"]["6001.0"] = [dict(
            bad["putExpDateMap"]["2027-01-15:30"]["6000.0"][0],symbol="SPXW  270115P06000000",strikePrice=6001)]
        bad["numberOfContracts"] = 2
        with self.assertRaises(options.OptionHistoryError):
            options.populate("SPX",cache=True,path=self.path,chain_loader=lambda *a,**kw:bad)
        with self.assertRaises(SchwabAPIError):
            options.populate("SPX",cache=True,path=self.path,chain_loader=lambda *a,**kw:(_ for _ in ()).throw(SchwabAPIError("offline")))
        self.assertEqual(len(options.contracts("SPX",path=self.path)),1)
        self.assertEqual(len(options.observations("SPX",path=self.path)),1)
        self.assertEqual(options.snapshots("SPX",path=self.path).status.tolist(),["success","failed","failed","failed"])

    def test_cli(self):
        from tradeplans import conf
        with patch.object(conf,"DB_PATH",str(self.path)),patch.object(options,"get_option_chain",return_value=chain()):
            for argv in (["options","populate","SPX","--cache","--json"],
                         ["options","observations","SPX","--json"]):
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertEqual(dispatch(build_parser().parse_args(argv)),0)
                self.assertEqual(json.loads(out.getvalue())[0]["bid"],10)
