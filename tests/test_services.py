"""Service integration with a fake OS manager and no broker access."""
from contextlib import closing, redirect_stderr, redirect_stdout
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
        self.enterContext(patch("tradeplans.services.pool.enabled", return_value=False))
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
        self.assertEqual(database.migrate(), database.SCHEMA_VERSION)
        self.assertEqual(services.get_instance("old").records[0]["state"], "UNMANAGED")
        self.assertEqual(database.initialize(), database.SCHEMA_VERSION)

    def test_existing_services_migrate_as_non_passive(self):
        with closing(sqlite3.connect(conf.DB_PATH)) as db, db:
            db.executescript(database.schema_sql().split("CREATE TABLE strategy_service")[0])
            db.executescript(database._migration_sql("007_strategy_service.sql"))
            db.execute("PRAGMA user_version=7")
            db.execute("""INSERT INTO strategy_service
                (service_id,strategy_id,file_path,definition_hash,service_name,current,
                 instance_id,submit,state,installed_at,updated_at)
                VALUES ('one','example','example.yaml','digest','slot',1,'live',1,'STOPPED','a','b')""")
        self.assertEqual(database.migrate(), database.SCHEMA_VERSION)
        row = registry.current("example")
        self.assertEqual((row["submit"], row["passive"], row["last_observation"]), (1, 0, None))
        with self.assertRaises(sqlite3.IntegrityError):
            registry.transition(row, "STARTING", passive=True)

    def test_passive_observes_real_account_inputs_without_executing(self):
        row = registry.prepare(self.register(), False, False, passive=True)
        registry.transition(row, "RUNNING")
        flat = [{"securitiesAccount": {"positions": []}}]
        held = [{"securitiesAccount": {"positions": [
            {"instrument": {"symbol": "SPY"}, "longQuantity": 1}]}}]
        quotes = {"SPY": {"quote": {"askPrice": 499, "bidPrice": 498, "lastPrice": 499}}}
        with (patch("tradeplans.brokers.schwab.api.get_positions", side_effect=[flat, held]),
              patch("tradeplans.brokers.schwab.quotes.get_quotes", return_value=quotes),
              patch.object(worker, "running_live", side_effect=AssertionError),
              patch("tradeplans.execution.simulation.SimulatedRunner", side_effect=AssertionError),
              worker._session(row, lambda: False) as update):
            self.assertFalse(update())
            first = services.get_instance(row["instance_id"]).records[0]
            self.assertIsNone(first["journal"])
            signal = first["last_observation"]
            self.assertTrue(signal["triggered"])
            self.assertIn("BUY", signal["action"])
            self.assertEqual(signal["next_step"], "manage")
            self.assertFalse(update())
            last = services.get_strategy("example").records[0]["last_observation"]
            self.assertFalse(last["triggered"])
            self.assertEqual(last["step"], "enter")
            self.assertIn("observed_at", last)
            self.assertFalse(registry.exposed("example"))

    def test_start_requires_exactly_one_mode_before_launch(self):
        self.register()
        original = registry.current("example")
        for flags in ([], ["--passive", "--submit"]):
            with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as exit_code:
                main(["strategy", "start", "example", *flags])
            self.assertEqual(exit_code.exception.code, 2)
            self.assertIn("--passive", err.getvalue())
            self.assertIn("--submit", err.getvalue())
        self.assertEqual(services.start_strategy("example").code, "INVALID_STATE")
        self.assertEqual(registry.current("example"), original)
        self.assertEqual(services.list_instances().records, [])
        self.start.assert_not_called()
        for mode in (0, 1):
            with self.assertRaises(ValueError), worker._session(
                    dict(original, passive=mode, submit=mode), lambda: False):
                self.fail("Worker accepted an ambiguous mode")

    def test_passive_cli_and_invalid_combinations(self):
        self.register()
        self.assertEqual(services.start_strategy("example", True, passive=True).code, "INVALID_STATE")
        self.assertEqual(services.start_strategy("example", passive="true").code, "INVALID_STATE")
        self.start.assert_not_called()
        with patch.object(services, "start_strategy", return_value=services.Result("OK")) as start:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(["strategy", "start", "example", "--passive"]), 0)
            start.assert_called_once_with("example", False, passive=True)

    def test_install_and_remove(self):
        source = self.source.read_text()
        result = services.install_strategy(strategy_yaml=source)
        self.assertEqual(result.code, "OK", result)
        path = Path(result.records[0]["file_path"])
        self.assertEqual(path.read_text(), source)
        self.assertEqual(services.install_strategy(strategy_yaml=source).code, "ALREADY_EXISTS")
        self.assertEqual(services.start_strategy("exam", passive=True).code, "NOT_FOUND")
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
        with patch("tradeplans.monitoring.strategy.schwab_snapshot",
                   return_value={"positions.shares.is_flat": True, "market.ask": 499}), patch.object(
                worker, "running_live", side_effect=AssertionError):
            try:
                result = services.start_strategy("example", passive=True)
                self.assertEqual(result.code, "OK", result)
                instance = result.records[0]["instance_id"]
                self.assertEqual(result.records[0]["pid"], os.getpid())
                self.assertEqual(services.start_strategy("example", passive=True).code, "ALREADY_RUNNING")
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
        self.assertEqual(services.start_strategy("example", passive=True).code, "START_FAILED")
        self.start.side_effect = None
        with patch.object(services, "TIMEOUT", 0):
            self.assertEqual(services.start_strategy("example", passive=True).code, "TIMEOUT")
        self.assertEqual(registry.current("example")["state"], "FAILED")
        self.assertEqual(len(services.list_instances().records), 2)

    def test_startup_identity_failures_are_specific_and_persisted(self):
        self.register()
        expected = "2026-12-20T02:30:30.6514003Z"
        observed = "2026-12-20T02:30:30.6514004Z"

        def ready(name):
            registry.transition(registry.current("example"), "READY", pid=7516,
                                process_started_at=expected)

        self.start.side_effect = ready
        cases = (
            (None, None, ["no active PID", "7516"]),
            (8111, None, ["PID mismatch", "7516", "8111"]),
            (7516, None, ["Creation time mismatch", "7516", expected, observed]),
            (7516, PermissionError("private"), ["Creation time query failed", "7516", "PermissionError"]),
            (RuntimeError("private"), None, ["Service PID query failed", "7516", "RuntimeError"]),
        )
        for actual, error, fragments in cases:
            with self.subTest(actual=actual, error=error), patch.object(
                    native, "process_start", return_value=observed, side_effect=error) as clock:
                self.pid.side_effect = [None, actual]
                result = services.start_strategy("example", passive=True)
                self.assertEqual(result.code, "START_FAILED")
                self.assertEqual(result.records[0]["state"], "FAILED")
                self.assertEqual(result.message, registry.current("example")["exit_detail"])
                self.assertNotIn("private", result.message)
                for fragment in fragments:
                    self.assertIn(fragment, result.message)
                if actual != 7516:
                    clock.assert_not_called()

    def test_worker_time_query_failure_before_booting(self):
        row = registry.prepare(self.register(), False, False)
        with patch.object(native, "process_start", side_effect=PermissionError("private")):
            with self.assertRaises(PermissionError):
                worker.execute(row["service_name"], threading.Event())
        last = registry.current("example")
        self.assertEqual(last["state"], "FAILED")
        self.assertIn("Worker creation time query failed", last["exit_detail"])
        self.assertNotIn("private", last["exit_detail"])

    def test_delayed_pid_waits_for_ready(self):
        self.register()
        self.pid.side_effect = [None, None, 7516]

        def publish(_):
            registry.transition(registry.current("example"), "READY", pid=7516,
                                process_started_at="expected")
            self.pid.side_effect = [7516]

        with patch.object(services.time, "sleep", side_effect=publish), patch.object(
                native, "process_start", return_value="expected"):
            reply = services.start_strategy("example", passive=True)
        self.assertEqual(reply.code, "OK", reply)
        self.assertEqual(reply.records[0]["state"], "RUNNING")

    def test_filetime_preserves_windows_precision(self):
        self.assertEqual(native._filetime_utc(116444736000000001), "1970-01-01T00:00:00.0000001Z")

    @unittest.skipUnless(os.name == "nt", "Windows process identity")
    def test_get_process_times_without_shell(self):
        with patch.object(native, "_run", side_effect=AssertionError):
            stamp = native.process_start(os.getpid())
            self.assertRegex(stamp, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{7}Z$")
            self.assertEqual(native.process_start(os.getpid()), stamp)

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

    def test_live_resume_keeps_instance_and_requires_explicit_authorization(self):
        from tradeplans.store.journal import SQLiteJournal
        row = registry.prepare(self.register(), True, False)
        instance = row["instance_id"]
        registry.transition(row, "STOPPED")
        with SQLiteJournal(instance, row["definition_hash"], "test") as journal:
            journal.activate("enter", plan_id="example")
        self.assertEqual(services.resume_strategy(instance).code, "INVALID_STATE")
        self.assertEqual(services.resume_strategy(instance[:8], True).code, "NOT_FOUND")
        self.start.assert_not_called()
        # An intervening simulation must not erase the live binding.
        simulation = registry.prepare(registry.current("example"), False, False)
        registry.transition(simulation, "STOPPED")
        stop = threading.Event()
        thread = threading.Thread(target=worker.execute, args=(row["service_name"], stop))
        self.pid.side_effect = lambda _: os.getpid() if thread.is_alive() else None
        self.start.side_effect = lambda _: thread.start()
        with patch.object(worker, "running_live") as live:
            session = live.return_value.__enter__.return_value
            session.update.return_value = False
            try:
                reply = services.resume_strategy(instance, True)
                self.assertEqual(reply.code, "OK", reply)
                self.assertEqual(reply.records[0]["instance_id"], instance)
                self.assertEqual(live.call_args.kwargs["resume"], instance)
                self.assertEqual(live.call_args.kwargs["expected_hash"], row["definition_hash"])
                self.assertEqual(services.stop_strategy(instance).code, "OK")
                session.record_shutdown.assert_called_once()
            finally:
                stop.set()
                thread.join(5)

    def test_unresolved_ownership_blocks_removal_and_fresh_start(self):
        from tradeplans.store.journal import SQLiteJournal
        row = registry.prepare(self.register(), True, False)
        instance = row["instance_id"]
        registry.transition(row, "STOPPED")
        with SQLiteJournal(instance, row["definition_hash"], "test") as journal:
            journal.activate("enter", plan_id="example")
        with closing(database.connect()) as db, db:
            db.execute("INSERT INTO strategy_owned_leg VALUES (?, 'shares', 'EQUITY', 'SPY', 1)", (instance,))
        self.assertEqual(services.remove_strategy("example").code, "INVALID_STATE")
        self.assertEqual(services.start_strategy("example", True).code, "INVALID_STATE")
        self.remove.assert_not_called()
        self.start.assert_not_called()

    def test_passive_service_can_monitor_stopped_exposure_and_stop(self):
        from tradeplans.store.journal import SQLiteJournal
        row = registry.prepare(self.register(), True, False)
        registry.transition(row, "STOPPED")
        with SQLiteJournal(row["instance_id"], row["definition_hash"], "test") as journal:
            journal.activate("enter", plan_id="example")
        with closing(database.connect()) as db, db:
            db.execute("INSERT INTO strategy_owned_leg VALUES (?, 'shares', 'EQUITY', 'SPY', 1)",
                       (row["instance_id"],))
        stop = threading.Event()
        polled = threading.Event()
        thread = threading.Thread(target=worker.execute, args=(row["service_name"], stop))
        self.pid.side_effect = lambda _: os.getpid() if thread.is_alive() else None
        self.start.side_effect = lambda _: thread.start()
        publish = registry.observe

        def capture(*args):
            publish(*args)
            polled.set()

        with (patch("tradeplans.monitoring.strategy.schwab_snapshot",
                    return_value={"positions.shares.is_flat": True, "market.ask": 499}) as snapshot,
              patch.object(registry, "observe", side_effect=capture),
              patch.object(worker, "running_live", side_effect=AssertionError),
              patch("tradeplans.execution.simulation.SimulatedRunner", side_effect=AssertionError)):
            try:
                result = services.start_strategy("example", passive=True)
                self.assertEqual(result.code, "OK", result)
                instance = result.records[0]["instance_id"]
                self.assertTrue(polled.wait(5))
                self.assertEqual(snapshot.call_args.kwargs, {"read_account_positions": True})
                self.assertEqual(services.stop_strategy(instance).code, "OK")
            finally:
                stop.set()
                if thread.ident is not None:
                    thread.join(5)
        self.assertEqual(services.resume_strategy(instance, True).code, "INVALID_STATE")
        self.assertEqual(services.remove_strategy("example").code, "INVALID_STATE")
        self.assertTrue(registry.exposed("example"))

    def test_pid_reuse_is_not_a_match(self):
        self.pid.return_value = os.getpid()
        self.assertFalse(native.verified(dict(service_name="example", pid=os.getpid(),
                                              process_started_at="yesterday")))


class ManagerTests(unittest.TestCase):
    def test_native_service_configuration(self):
        import plistlib
        import sys

        name = "tradeplans-" + "1" * 32
        args = [sys.executable, "-I", "-m", "tradeplans.service_host", name, "payload"]
        self.enterContext(patch.object(native, "command", return_value=args))
        run = self.enterContext(patch.object(native, "_run"))
        temp = self.enterContext(tempfile.TemporaryDirectory())
        unit = Path(temp) / "test.service"
        plist = Path(temp) / "test.plist"
        with patch.object(sys, "platform", "linux"), patch.object(native, "_unit", return_value=unit):
            native.install(name)
            self.assertIn("Restart=no", unit.read_text())
            self.assertNotIn("WantedBy", unit.read_text())
            native.start(name)
            run.assert_called_with("systemctl", "--user", "start", name + ".service")
            native.remove(name)
            self.assertFalse(unit.exists())
        self.enterContext(patch.object(native, "_domain", return_value="gui/501"))
        with patch.object(sys, "platform", "darwin"), patch.object(native, "_plist", return_value=plist):
            native.install(name)
            data = plistlib.loads(plist.read_bytes())
            self.assertEqual(data["ProgramArguments"], args)
            self.assertFalse(data["RunAtLoad"] or data["KeepAlive"])
            native.start(name)
            run.assert_called_with("launchctl", "kickstart", "gui/501/" + name)
            native.remove(name)
            self.assertFalse(plist.exists())
        with patch.object(sys, "platform", "win32"):
            with self.assertRaises(PermissionError):
                native.install(name)
            with self.assertRaises(PermissionError):
                native.remove(name)
            native.start(name)
            run.assert_called_with("sc.exe", "start", name)
