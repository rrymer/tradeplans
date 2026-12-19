"""Service integration with a fake OS manager and no broker access."""
from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from tradeplans import conf, services
from tradeplans.cli.main import main
from tradeplans.services import native, registry, worker
from tradeplans.store import database
from tradeplans.strategy.scaffold import initialize_strategy


class ServiceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = initialize_strategy(self.root / "example.yaml")
        self.enterContext(patch.object(conf, "DB_PATH", str(self.root / "db")))
        self.enterContext(patch.object(conf, "ISOLATED_ENVIRONMENT", True))
        self.install = self.enterContext(patch.object(native, "install"))
        self.remove = self.enterContext(patch.object(native, "remove"))
        self.start = self.enterContext(patch.object(native, "start"))
        self.pid = self.enterContext(patch.object(native, "pid", return_value=None))

    def register(self):
        result = services.install_strategy(file_path=self.source)
        self.assertEqual(result.code, "OK", result)
        return result.records[0]

    def test_migration_preserves_existing_journal(self):
        with closing(sqlite3.connect(conf.DB_PATH)) as db, db:
            db.executescript(database.schema_sql().split("CREATE TABLE strategy_service")[0])
            db.execute("PRAGMA user_version=6")
            db.execute("INSERT INTO strategy_instance VALUES ('old','digest','acct','entry',0)")
        self.assertEqual(database.migrate(), 7)
        self.assertEqual(services.get_instance("old").records[0]["state"], "UNMANAGED")
        self.assertEqual(database.initialize(), 7)

    def test_install_and_remove(self):
        source = self.source.read_text()
        result = services.install_strategy(strategy_yaml=source)
        self.assertEqual(result.code, "OK", result)
        path = Path(result.records[0]["file_path"])
        self.assertEqual(path.read_text(), source)
        self.assertEqual(services.install_strategy(strategy_yaml=source).code, "ALREADY_EXISTS")
        self.assertEqual(services.start_strategy("exam").code, "NOT_FOUND")
        self.assertEqual(services.remove_strategy("example").code, "OK")
        self.assertTrue(path.exists())
        self.assertEqual(services.install_strategy(strategy_yaml=source).code, "ALREADY_EXISTS")
        self.assertEqual(services.list_strategies().records, [])
        self.start.assert_not_called()

    def test_invalid_and_changed(self):
        for value in ("bad: yaml", self.source.read_text().replace("example", "../x")):
            self.assertEqual(services.install_strategy(strategy_yaml=value).code, "INVALID_DEFINITION")
        self.register()
        self.source.write_text("# different")
        self.assertEqual(services.start_strategy("example", True).code, "INVALID_DEFINITION")
        self.start.assert_not_called()

    def test_service_worker_and_shutdown(self):
        self.register()
        stop = threading.Event()
        thread = threading.Thread(target=worker.execute, args=(native.service_name("example"), stop))
        self.pid.side_effect = lambda _: os.getpid() if thread.is_alive() else None
        self.start.side_effect = lambda _: thread.start()
        with patch.object(worker.SimulatedRunner, "update", return_value=False), patch.object(
                worker, "running_live", side_effect=AssertionError):
            try:
                result = services.start_strategy("example")
                self.assertEqual(result.code, "OK", result)
                instance = result.records[0]["instance_id"]
                self.assertEqual(result.records[0]["pid"], os.getpid())
                self.assertEqual(services.start_strategy("example").code, "ALREADY_RUNNING")
                self.assertEqual(services.remove_strategy("example").code, "INVALID_STATE")
                self.assertEqual(services.stop_strategy(instance[:8]).code, "NOT_FOUND")
                self.assertEqual(services.stop_strategy(instance).code, "OK")
            finally:
                stop.set()
                thread.join(5)
        self.assertEqual(services.resume_strategy(instance, True).code, "INVALID_STATE")
        self.assertEqual(services.remove_strategy("example").code, "OK")
        self.assertEqual(services.get_instance(instance).code, "OK")

    def test_start_failure_and_timeout_disarm(self):
        self.register()
        self.start.side_effect = RuntimeError("failed")
        self.assertEqual(services.start_strategy("example").code, "START_FAILED")
        self.start.side_effect = None
        with patch.object(services, "TIMEOUT", 0):
            self.assertEqual(services.start_strategy("example").code, "TIMEOUT")
        self.assertEqual(registry.current("example")["state"], "FAILED")
        self.assertEqual(len(services.list_instances().records), 2)

    def test_stale_pid_never_stopped(self):
        row = registry.prepare(self.register(), False, False)
        registry.transition(row, "RUNNING", pid=123)
        self.pid.return_value = 456
        self.assertEqual(services.get_strategy("example").records[0]["state"], "INTERRUPTED")
        self.assertEqual(services.stop_strategy(row["instance_id"]).code, "INVALID_STATE")

    def test_cli(self):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["strategy", "install", str(self.source)]), 0)
        self.assertEqual(json.loads(output.getvalue())["records"][0]["strategy_id"], "example")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["strategy", "status"]), 0)
            self.assertEqual(main(["strategy", "remove", "exam"]), 1)
