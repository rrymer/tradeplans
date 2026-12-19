"""Schema-only tests for durable option contracts and historical observations."""
from contextlib import closing
from importlib.resources import files
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from tradeplans.store import database


class OptionHistorySchemaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/"db.sqlite3"
        p = patch.object(database,"legacy_db_path",return_value=self.path.parent/"missing")
        p.start()
        self.addCleanup(p.stop)

    def test_migrate_v5_preserves_candles_and_instruments(self):
        root = files("tradeplans.store").joinpath("schema","migrations")
        with closing(sqlite3.connect(self.path)) as db:
            for name in ("001_initial.sql","002_execution.sql","003_watchlists.sql",
                         "004_etfs.sql","005_price_history.sql"):
                db.executescript(root.joinpath(name).read_text())
            db.execute("PRAGMA user_version=5")
            db.execute("INSERT INTO instruments(id,symbol,asset_type) VALUES (1,'$SPX','INDEX')")
            db.execute("INSERT INTO price_candles VALUES (1,'Schwab','daily',1,0,1700000000000,10,12,9,11,0,'fixture')")
            db.commit()
        self.assertEqual(database.migrate(self.path), database.SCHEMA_VERSION)
        self.assertEqual(database.migrate(self.path), database.SCHEMA_VERSION)
        with closing(database.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT close FROM price_candles").fetchone()[0],11)
            self.assertEqual(db.execute("SELECT symbol FROM instruments").fetchone()[0],"$SPX")
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_multiple_captures_and_contract_identity(self):
        with closing(database.connect(self.path)) as db, db:
            db.execute("INSERT INTO instruments(id,symbol,asset_type) VALUES (1,'$SPX','INDEX'),(2,'SPY','EQUITY')")
            for ident, symbol, root in ((1,"SPX   270115P06000000","SPX"),(2,"SPXW  270115P06000000","SPXW")):
                db.execute("INSERT INTO option_contracts(id,underlying_instrument_id,source,symbol,option_root,"
                           "expiration_date,put_call,strike_mills,first_seen_ms) VALUES (?,1,'Schwab',?,?,'2027-01-15','PUT',6000000,1000)",
                           (ident,symbol,root))
            for snapshot, stamp in ((1,2000),(2,3000)):
                db.execute("INSERT INTO option_chain_snapshots(id,underlying_instrument_id,source,captured_at_ms,"
                           "request_json,status,contract_count) VALUES (?,1,'Schwab',?,'{}','success',1)",(snapshot,stamp))
                db.execute("INSERT INTO option_observations(snapshot_id,contract_id,underlying_instrument_id,source,bid,ask,"
                           "implied_volatility,delta,theta) VALUES (?,1,1,'Schwab',?,?,?,?,-1)",
                           (snapshot,10+snapshot,12+snapshot,20+snapshot,-.3))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM option_contracts").fetchone()[0],2)
            rows=db.execute("SELECT bid,implied_volatility FROM option_observations ORDER BY snapshot_id").fetchall()
            self.assertEqual([tuple(row) for row in rows],[(11,21),(12,22)])
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO option_observations(snapshot_id,contract_id,underlying_instrument_id,source) VALUES (1,1,1,'Schwab')")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO option_observations(snapshot_id,contract_id,underlying_instrument_id,source) VALUES (1,2,2,'Schwab')")
            db.execute("INSERT INTO option_chain_snapshots(id,underlying_instrument_id,source,captured_at_ms,request_json,status,error)"
                       " VALUES (3,1,'Schwab',4000,'{}','failed','network')")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO option_observations(snapshot_id,contract_id,underlying_instrument_id,source) VALUES (3,1,1,'Schwab')")
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_failed_migration_is_atomic(self):
        database.initialize(self.path)
        with closing(database.connect(self.path)) as db:
            db.executescript("DROP TABLE strategy_service; DROP TABLE option_observations; DROP TABLE option_chain_snapshots; DROP TABLE option_contracts; PRAGMA user_version=5;")
        with patch.object(database,"_validate_v6",side_effect=database.DatabaseError("fixture")):
            with self.assertRaises(database.DatabaseError):
                database.migrate(self.path)
        self.assertEqual(database.status(self.path)["schema_version"],5)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='option_contracts'").fetchone())
