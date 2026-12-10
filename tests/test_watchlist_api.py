import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from tradeplans.analytics import watchlists
from tradeplans.cli.dispatcher import dispatch
from tradeplans.cli.parser import build_parser
from tradeplans.store import database
from tradeplans.store.watchlists import WatchlistStore, WatchlistError


class WatchlistAPITests(unittest.TestCase):
    def test_round_trip_and_protection(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(database,"legacy_db_path",return_value=Path(tmp)/"missing"):
            path = Path(tmp)/"db.sqlite3"
            watchlists.create("chips", symbols=["NVDA","amd"], path=path)
            self.assertEqual(watchlists.add("CHIPS",["NVDA"],path=path),0)
            self.assertEqual(watchlists.get("chips",path=path).symbol.tolist(),["AMD","NVDA"])
            with WatchlistStore(path) as store:
                store.create("system",kind="system",source="fixture")
                ident = store.register_instrument("NVDA")
                store.classify(ident,taxonomy="fixture",source="fixture",sector="Technology",industry="Semiconductors")
                store.classify(ident,taxonomy="other",source="other",sector="Tech")
            self.assertEqual(watchlists.get("chips",industry="Semiconductors",path=path).symbol.tolist(),["NVDA"])
            grouped = watchlists.group("chips",taxonomy="fixture",source="fixture",path=path)
            self.assertEqual(grouped.member_count.sum(),2)
            out = Path(tmp)/"chips.csv"
            self.assertEqual(watchlists.export_csv("chips",out,path=path),2)
            self.assertEqual(watchlists.import_csv("copy",out,path=path),2)
            with self.assertRaises(FileExistsError):
                watchlists.export_csv("chips",out,path=path)
            for call in (lambda: watchlists.add("system","NVDA",path=path),
                         lambda: watchlists.remove("system","NVDA",path=path),
                         lambda: watchlists.delete("system",path=path),
                         lambda: watchlists.import_csv("system",out,path=path)):
                with self.assertRaises(WatchlistError):
                    call()
            with self.assertRaises(WatchlistError):
                watchlists.add("chips",[{"symbol":"AVGO"},{"symbol":"BAD","weight":2}],path=path)
            self.assertNotIn("AVGO",watchlists.get("chips",path=path).symbol.tolist())
            self.assertEqual(watchlists.remove("copy",["AMD","NVDA"],path=path),2)
            watchlists.delete("copy",path=path)
            self.assertEqual(watchlists.list(kind="user",path=path).name.tolist(),["chips"])

    def test_cli(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(database,"legacy_db_path",return_value=Path(tmp)/"missing"):
            path = Path(tmp)/"db.sqlite3"
            with patch.object(watchlists,"WatchlistStore",side_effect=lambda _: WatchlistStore(path)):
                def run(*args):
                    output = io.StringIO()
                    with redirect_stdout(output):
                        self.assertEqual(dispatch(build_parser().parse_args(args)),0)
                    return json.loads(output.getvalue())
                run("watchlist","create","chips","NVDA","--json")
                self.assertEqual(run("watchlists","add","chips","AMD","--json"),{"added":1})
                self.assertEqual([row["symbol"] for row in run("watchlist","show","chips","--json")],["AMD","NVDA"])
                self.assertEqual(run("watchlist","remove","chips","AMD","--json"),{"removed":1})
                self.assertEqual(run("watchlist","list","--json")[0]["member_count"],1)
