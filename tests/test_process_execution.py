"""Spawn real independent interpreters. No credentials, broker calls or orders."""

import io
import multiprocessing
import os
import signal
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from tradeplans import conf
from tradeplans.brokers.schwab import auth
from tradeplans.cli.main import main
from tradeplans.execution import live
from tradeplans.execution.order import OrderStatus
from tradeplans.execution.state import EventKind, StrategyEvent
from tradeplans.locks import LockBusy, file_lock
from tradeplans.store import database
from tradeplans.store.instances import list_instances
from tradeplans.store.journal import JournalError, SQLiteJournal


def reserve(journal, symbol):
    event = StrategyEvent(
        kind=EventKind.ACTION_RESERVED,
        instance_id=journal.instance_id,
        definition_hash="hash",
        step_key="entry",
        action_path="0.0",
        invocation_id="invocation",
        data={
            "action": "BUY",
            "target": "shares",
            "order_id": None,
            "payload": {
                "orderLegCollection": [
                    {
                        "instruction": "BUY",
                        "quantity": 1,
                        "instrument": {"assetType": "EQUITY", "symbol": symbol},
                    }
                ]
            },
        },
    )
    journal.reserve_order(event)


def hold_reservation(path, ready, release):
    with SQLiteJournal("first", "hash", "account", path=path) as journal:
        journal.activate("entry")
        with journal.account_guard({("EQUITY", "SPY")}):
            reserve(journal, "SPY")
            ready.set()
            release.wait(30)


def run_worker(path, plan, ready, stop):
    # Isolate external services only. Exercise the production live session,
    # journal, startup, signal ownership and polling loop in each interpreter.
    def tick():
        ready.set()
        if stop.wait(15):
            signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
        else:
            raise RuntimeError("Timed out waiting for parent")
        return {}

    with (
        patch.object(conf, "DB_PATH", str(path)),
        patch.object(live, "account_numbers", return_value="account"),
        patch.object(live, "SchwabHTTPTransport", autospec=True),
        patch.object(live.AccountAdopter, "snapshot", side_effect=tick),
        patch.object(live.AccountAdopter, "check_orders"),
        patch.object(live.AccountAdopter, "holdings", return_value={}),
        redirect_stdout(io.StringIO()),
    ):
        if main(["strategy", "run", str(plan), "--submit"]):
            raise RuntimeError("Worker failed")


def token_worker(root, barrier):
    # Use only disposable, synthetic values in this test directory.
    def read(name):
        path = root / name
        return path.read_text() if path.exists() else None

    def write(name, value):
        (root / name).write_text(value)

    def request(data):
        with (root / "requests").open("a") as stream:
            stream.write("refresh\n")
        time.sleep(0.15)
        return {"access_token": "fresh", "refresh_token": "rotated", "expires_in": 3600}

    with (
        patch.object(Path, "home", return_value=root),
        patch.object(auth, "get_secret", side_effect=read),
        patch.object(auth, "set_secret", side_effect=write),
        patch.object(auth, "_token_request", side_effect=request),
    ):
        barrier.wait(timeout=15)
        if auth.get_access_token() != "fresh":
            raise RuntimeError("Expected refreshed token")


class ProcessTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "state.sqlite3"
        self.enterContext(
            patch.object(database, "legacy_db_path", return_value=self.root / "legacy")
        )
        database.initialize(self.path)
        self.ctx = multiprocessing.get_context("spawn")

    def spawn(self, target, *args):
        process = self.ctx.Process(target=target, args=args)
        process.start()

        def cleanup():
            if process.is_alive():
                process.kill()
            process.join(10)
            process.close()

        self.addCleanup(cleanup)
        return process

    def test_independent_live_processes(self):
        source = """strategy:
  id: plan_SYMBOL
  name: plan_SYMBOL
  version: 1
  streams:
    quote0: {source: "SCHWAB:SYMBOL", timeframe: quote}
  positions:
    shares: {type: EQUITY, symbol: SYMBOL}
  entry: enter
  steps:
    enter:
      destination: done
      rules:
        - repeat: ONCE
          when: {op: "*"}
          actions:
            - {action: ADVANCE}
    done:
      rules: []
"""
        workers = []
        for symbol in ("SPY", "QQQ"):
            plan = self.root / (symbol + ".yaml")
            plan.write_text(source.replace("SYMBOL", symbol))
            ready, stop = self.ctx.Event(), self.ctx.Event()
            worker = self.spawn(run_worker, self.path, plan, ready, stop)
            self.assertTrue(ready.wait(12))
            workers.append((worker, stop))
        workers[0][1].set()
        workers[0][0].join(10)
        self.assertEqual(workers[0][0].exitcode, 0)
        self.assertTrue(workers[1][0].is_alive())
        workers[1][1].set()
        workers[1][0].join(10)
        self.assertEqual(workers[1][0].exitcode, 0)
        rows = list_instances(path=self.path)
        self.assertEqual(len(rows), 2)
        for row in rows:
            with SQLiteJournal(
                row.instance_id, row.definition_hash, "account", path=self.path
            ) as journal:
                self.assertEqual(
                    journal.events()[-1].kind, EventKind.RUN_SHUTDOWN_COMPLETED
                )

    def test_disjoint_instruments_and_partial_acquisition_cleanup(self):
        spy, qqq = ("EQUITY", "SPY"), ("EQUITY", "QQQ")
        with (
            SQLiteJournal("a", "hash", "account", path=self.path) as first,
            SQLiteJournal("b", "hash", "account", path=self.path) as second,
            first.active_instruments({spy}),
        ):
            with (
                self.assertRaisesRegex(JournalError, "instrument"),
                second.active_instruments({qqq, spy}),
            ):
                pass
            with second.active_instruments({qqq}):
                second.activate("entry")

    def test_crash_releases_locks_without_losing_order_evidence(self):
        ready, release = self.ctx.Event(), self.ctx.Event()
        worker = self.spawn(hold_reservation, self.path, ready, release)
        self.assertTrue(ready.wait(12))
        with (
            self.assertRaises(JournalError),
            SQLiteJournal("first", "hash", "account", path=self.path),
        ):
            pass
        with SQLiteJournal("second", "hash", "account", path=self.path) as second:
            second.activate("entry")  # No SQLite transaction held during broker I/O.
            with (
                patch.object(conf, "HTTP_TIMEOUT_SECONDS", 0),
                self.assertRaises(LockBusy),
                second.account_guard(set()),
            ):
                pass
            with (
                SQLiteJournal(
                    "third", "hash", "other-account", path=self.path
                ) as other,
                other.account_guard({("EQUITY", "SPY")}),
            ):
                other.activate("entry")
                reserve(other, "SPY")
            worker.kill()
            worker.join(10)
            self.assertIsNotNone(worker.exitcode)
            with SQLiteJournal("first", "hash", "account", path=self.path) as recovered:
                self.assertEqual(
                    recovered.recover("first").unresolved_invocations, ("invocation",)
                )
            with (
                self.assertRaisesRegex(JournalError, "unresolved"),
                second.account_guard({("EQUITY", "SPY")}),
            ):
                pass
            with self.assertRaisesRegex(JournalError, "unresolved"):
                reserve(second, "SPY")
            with second.account_guard({("EQUITY", "QQQ")}):
                reserve(second, "QQQ")

    def test_processes_refresh_once(self):
        (self.root / "refresh_token").write_text("prior")
        barrier = self.ctx.Barrier(2)
        workers = [self.spawn(token_worker, self.root, barrier) for _ in range(2)]
        for worker in workers:
            worker.join(20)
            self.assertEqual(worker.exitcode, 0)
        self.assertEqual((self.root / "requests").read_text().splitlines(), ["refresh"])
        self.assertEqual((self.root / "refresh_token").read_text(), "rotated")

    @unittest.skipIf(os.name == "nt", "legacy journal was POSIX-only")
    def test_legacy_writer_excluded(self):
        with (
            file_lock(Path(str(self.path) + ".execution.lock")),
            self.assertRaises(JournalError),
            SQLiteJournal("i", "h", "account", path=self.path),
        ):
            pass

    def test_account_guard_ends_before_polling(self):
        with (
            SQLiteJournal("a", "hash", "account", path=self.path) as first,
            SQLiteJournal("b", "hash", "account", path=self.path) as second,
            patch.object(conf, "HTTP_TIMEOUT_SECONDS", 0),
        ):
            service = Mock(instrument_keys={("EQUITY", "SPY")})
            order = live._LiveOrder(
                Mock(),
                journal=first,
                context=Mock(),
                transport=Mock(),
                ownership=first,
                service=service,
            )

            def blocked():
                with self.assertRaises(LockBusy), second.account_guard(set()):
                    pass

            def poll():
                with second.account_guard(set()):
                    return OrderStatus.FILLED

            order.reserve = blocked
            order.submit = blocked
            order.get_status = poll
            order.record_status = Mock()
            order.filled = Mock()
            order.execute(shutdown_requested=lambda: False)
            order.filled.assert_called_once()
