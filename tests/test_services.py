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

    def test_existing_live_services_survive_migration(self):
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
        self.assertEqual(row["submit"], 1)
        self.assertNotIn("passive", row)
        self.assertNotIn("last_observation", row)

    def test_managed_execution_requires_submit(self):
        original = self.register()
        for verb in ("start", "resume"):
            for flags in ([], ["--passive"], ["--passive", "--submit"]):
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                    main(["strategy", verb, "example", *flags])
                self.assertEqual(error.exception.code, 2)
        self.assertEqual(services.start_strategy("example").code, "INVALID_STATE")
        for value in (False, 1, "true", None):
            self.assertEqual(services.start_strategy("example", value).code, "INVALID_STATE")
        self.assertEqual(registry.current("example"), original)
        self.assertEqual(services.list_instances().records, [])
        self.start.assert_not_called()
        with patch.object(services, "start_strategy", return_value=services.Result("OK")) as start:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(["strategy", "start", "example", "--submit"]), 0)
            start.assert_called_once_with("example", True)

    def test_legacy_non_live_instance_cannot_execute_or_resume(self):
        row = self.register()
        registry.transition(row, "STOPPED", instance_id="old", submit=0, passive=1)
        old = registry.instance("old")
        with patch.object(worker, "running_live") as live:
            with self.assertRaises(ValueError), worker._session(old, lambda: False):
                self.fail("Worker accepted an unauthorized launch")
            live.assert_not_called()
        self.assertEqual(services.resume_strategy("old", True).code, "INVALID_STATE")
        self.start.assert_not_called()
        self.assertEqual(services.remove_strategy("example").code, "OK")

    def test_install_and_remove(self):
        source = self.source.read_text()
        result = services.install_strategy(strategy_yaml=source)
        self.assertEqual(result.code, "OK", result)
        path = Path(result.records[0]["file_path"])
        self.assertEqual(path.read_text(), source)
        self.assertEqual(services.install_strategy(strategy_yaml=source).code, "ALREADY_EXISTS")
        self.assertEqual(services.start_strategy("exam", submit=True).code, "NOT_FOUND")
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
        with patch.object(worker, "running_live") as live:
            session = live.return_value.__enter__.return_value
            session.update.return_value = False
            try:
                result = services.start_strategy("example", submit=True)
                self.assertEqual(result.code, "OK", result)
                instance = result.records[0]["instance_id"]
                self.assertIs(live.call_args.kwargs["submit"], True)
                self.assertEqual(live.call_args.kwargs["new_instance_id"], instance)
                self.assertEqual(result.records[0]["pid"], os.getpid())
                self.assertEqual(services.start_strategy("example", submit=True).code, "ALREADY_RUNNING")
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
        self.assertEqual(services.start_strategy("example", submit=True).code, "START_FAILED")
        self.start.side_effect = None
        with patch.object(services, "TIMEOUT", 0):
            self.assertEqual(services.start_strategy("example", submit=True).code, "TIMEOUT")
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
                result = services.start_strategy("example", submit=True)
                self.assertEqual(result.code, "START_FAILED")
                self.assertEqual(result.records[0]["state"], "FAILED")
                self.assertEqual(result.message, registry.current("example")["exit_detail"])
                self.assertNotIn("private", result.message)
                for fragment in fragments:
                    self.assertIn(fragment, result.message)
                if actual != 7516:
                    clock.assert_not_called()

    def test_worker_time_query_failure_before_booting(self):
        row = registry.prepare(self.register(), True, False)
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
            reply = services.start_strategy("example", submit=True)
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
        row = registry.prepare(self.register(), True, False)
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
        # An intervening start must not erase the live binding.
        another = registry.prepare(registry.current("example"), True, False)
        registry.transition(another, "STOPPED")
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

    def test_failed_launch_without_journal_is_identifiable_and_removable(self):
        row = self.register()
        instance = "00000000-0000-4000-8000-000000000001"
        registry.transition(row, "FAILED", instance_id=instance, exit_detail="PlanConditionError")
        self.assertFalse(services.get_strategy("example").records[0]["journal_present"])
        with patch("tradeplans.brokers.schwab.api.account_numbers", side_effect=AssertionError):
            for operation in (services.journal_status, services.tail_journal, services.abandon_strategy,
                              services.reconcile_strategy, lambda key: services.resume_strategy(key, True)):
                result = operation(instance)
                self.assertEqual(result.code, "INVALID_STATE", result)
                self.assertIn("no execution journal", result.message)
            for verb in ("abandon", "reconcile"):
                with redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(main(["strategy", verb, instance]), 1)
                self.assertIn("strategy instances example", err.getvalue())
            self.assertEqual(services.journal_status("unknown").code, "NOT_FOUND")
            self.assertEqual(services.remove_strategy("example").code, "OK")
        self.start.assert_not_called()
        self.assertIsNone(services.get_instance(instance).records[0]["journal"])
        self.assertTrue(self.source.exists())

    def test_failed_launch_cannot_hide_an_older_position(self):
        from tradeplans.store.instances import resolve_instance_id
        from tradeplans.store.journal import SQLiteJournal
        row = self.register()
        registry.transition(row, "STOPPED", instance_id="abcdefgh-live", submit=1)
        with SQLiteJournal("abcdefgh-live", row["definition_hash"], "test") as journal:
            journal.activate("enter", plan_id="example")
        with closing(database.connect()) as db, db:
            db.execute("INSERT INTO strategy_owned_leg VALUES ('abcdefgh-live', 'shares', 'EQUITY', 'SPY', 1)")
        failed = registry.prepare(registry.current("example"), True, False)
        registry.transition(failed, "FAILED", instance_id="abcdefgh-failed", submit=0)
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            resolve_instance_id("abcdefgh")
        status = services.get_strategy("example")
        self.assertEqual(status.records[0]["blocking_instance_ids"], ["abcdefgh-live"])
        for result in (services.remove_strategy("example"), services.start_strategy("example", True)):
            self.assertEqual(result.code, "INVALID_STATE")
            self.assertEqual(result.records[0]["blocking_instance_ids"], ["abcdefgh-live"])
        self.assertTrue(services.get_instance("abcdefgh-live").records[0]["journal_present"])
        self.start.assert_not_called()
        self.remove.assert_not_called()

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
