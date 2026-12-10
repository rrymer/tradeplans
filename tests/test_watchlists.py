"""Offline tests for version 3 and local watchlist persistence."""
from contextlib import closing
from importlib.resources import files
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from tradeplans.store import database
from tradeplans.store.watchlists import WatchlistStore, WatchlistError


class WatchlistTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "watchlists.sqlite3"
        p = patch.object(database, "legacy_db_path", return_value=self.path.parent / "missing")
        p.start()
        self.addCleanup(p.stop)

    def test_migrate_v2_preserves_records(self):
        root = files("tradeplans.store").joinpath("schema", "migrations")
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript(root.joinpath("001_initial.sql").read_text())
            db.executescript(root.joinpath("002_execution.sql").read_text())
            db.execute("PRAGMA user_version=2")
            db.execute("INSERT INTO positions(id,instrument_key) VALUES ('p','EQUITY:SPY')")
            db.execute("INSERT INTO pending_orders(id,instrument_key) VALUES ('o','EQUITY:SPY')")
            db.execute("INSERT INTO strategy_instance(instance_id,definition_hash,account_key,active_step_key) "
                       "VALUES ('s','hash','account','entry')")
            db.commit()
        self.assertEqual(database.migrate(self.path), database.SCHEMA_VERSION)
        self.assertEqual(database.migrate(self.path), database.SCHEMA_VERSION)
        with closing(database.connect(self.path)) as db:
            for table in ("positions", "pending_orders", "strategy_instance"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_failed_migration_rolls_back(self):
        root = files("tradeplans.store").joinpath("schema", "migrations")
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript(root.joinpath("001_initial.sql").read_text())
            db.executescript(root.joinpath("002_execution.sql").read_text())
            db.execute("PRAGMA user_version=2")
        with patch.object(database, "_validate_v3", side_effect=database.DatabaseError("failed")):
            with self.assertRaises(database.DatabaseError):
                database.migrate(self.path)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='instruments'").fetchone())

    def test_shared_identity_and_persistence(self):
        with WatchlistStore(self.path) as store:
            store.create("Research")
            store.create("Income")
            self.assertEqual(store.create("research")["name"], "Research")
            first = store.add("Research", " spy ", weight=.25)
            self.assertEqual(store.add("Research", "SPY"), first)
            self.assertEqual(store.add("Income", "SPY", exchange="arca"), first)
            self.assertEqual(len(store.members("Research")), 1)
            self.assertEqual(store.members("Research")[0]["weight"], .25)
        with WatchlistStore(self.path) as store:
            self.assertTrue(store.remove("research", "SPY"))
            self.assertFalse(store.remove("research", "SPY"))
            self.assertEqual(store.members("Income")[0]["id"], first)
            self.assertEqual(store.register_instrument("SPY"), first)

    def test_system_protection_and_constraints(self):
        with WatchlistStore(self.path) as store:
            store.create("Listed", kind="system", source="Nasdaq")
            for call in (lambda: store.create("listed"),
                         lambda: store.add("Listed", "SPY"),
                         lambda: store.remove("Listed", "SPY")):
                with self.assertRaises(WatchlistError):
                    call()
            store.create("Personal")
            with self.assertRaises(WatchlistError):
                store.add("Personal", "SPY", weight=float("nan"))
            with self.assertRaises(sqlite3.IntegrityError), store.db:
                store.db.execute("INSERT INTO watchlist_members(watchlist_id,instrument_id) VALUES (999,999)")
            self.assertEqual(store.members("Listed"), [])

    def test_classifications_independent_of_membership(self):
        with WatchlistStore(self.path) as store:
            instrument = store.register_instrument("ABC")
            store.classify(instrument, taxonomy="T1", source="S1", sector="Technology", as_of="2026-12-08")
            store.classify(instrument, taxonomy="T2", source="S1")
            self.assertEqual(len(store.classifications(instrument)), 2)
            self.assertIsNone(store.classifications(instrument)[1]["sector"])
