"""Concurrency tests with disposable databases and no broker connection."""

import io
import signal
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Lock
from unittest.mock import Mock, patch

from tradeplans.brokers.schwab import auth
from tradeplans.cli.main import main
from tradeplans.execution import live
from tradeplans.execution.live import LivePlan, running_live
from tradeplans.store.instances import list_instances
from tradeplans.store.journal import JournalError, SQLiteJournal

PLAN = """strategy:
  id: plan_SYMBOL
  name: plan_SYMBOL
  version: 1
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


class LiveGroupTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.a, self.b = root / "a.yaml", root / "b.yaml"
        self.a.write_text(PLAN.replace("SYMBOL", "SPY"))
        self.b.write_text(PLAN.replace("SYMBOL", "QQQ"))
        self.plans = [LivePlan(self.a), LivePlan(self.b)]
        self.enterContext(patch("tradeplans.conf.DB_PATH", str(root / "db.sqlite3")))
        self.enterContext(
            patch(
                "tradeplans.store.database.legacy_db_path", return_value=root / "legacy"
            )
        )
        self.account = self.enterContext(
            patch.object(live, "account_numbers", return_value="account")
        )
        self.enterContext(patch.object(live.AccountAdopter, "check_orders"))
        self.enterContext(
            patch.object(live.AccountAdopter, "holdings", return_value={})
        )
        self.snapshot = self.enterContext(
            patch.object(live.AccountAdopter, "snapshot", return_value={})
        )
        self.enterContext(patch.object(live, "SchwabHTTPTransport", autospec=True))

    def test_background_workers_progress_independently_and_release_lock(self):
        unblock = Event()
        arrived = Event()

        def observe(service):
            if service.strategy.id == "plan_SPY":
                arrived.set()
                self.assertTrue(unblock.wait(5))
            return {}

        with (
            patch.object(live.AccountAdopter, "snapshot", new=observe),
            running_live(self.plans, submit=True, once=True) as group,
        ):
            first, second = group.futures.values()
            try:
                self.assertTrue(arrived.wait(3))
                second.result(timeout=3)
                self.assertFalse(first.done())
                with (
                    self.assertRaises(JournalError),
                    SQLiteJournal("third", "digest", "account"),
                ):
                    pass
            finally:
                unblock.set()
            group.wait()
        self.account.assert_called_once()
        self.assertEqual(
            {row.instance_id for row in list_instances()}, set(group.futures)
        )
        with SQLiteJournal("third", "digest", "account"):
            pass

    def test_second_startup_failure_cannot_run_first(self):
        with (
            patch.object(
                live.AccountAdopter, "reconcile", side_effect=[(), ("conflict",)]
            ),
            self.assertRaisesRegex(RuntimeError, "conflict"),
            running_live(self.plans, submit=True),
        ):
            self.fail("failed batch was exposed")
        self.snapshot.assert_not_called()

    def test_failed_ready_callback_releases_workers_without_trading(self):
        announce = Mock(side_effect=RuntimeError("output unavailable"))
        with (
            self.assertRaisesRegex(RuntimeError, "output unavailable"),
            running_live(self.plans, submit=True, on_ready=announce),
        ):
            self.fail("failed batch was exposed")
        self.snapshot.assert_not_called()

    def test_group_lease_expires(self):
        with SQLiteJournal.group(
            [("a", "hash"), ("b", "other")], "account"
        ) as journals:
            for journal in journals:
                journal.activate("enter")
        for journal in journals:
            with self.assertRaises(JournalError):
                journal.recover(journal.instance_id)

    def test_cli_once_and_resume(self):
        previous = signal.getsignal(signal.SIGINT)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(
                main(
                    [
                        "strategy",
                        "run",
                        str(self.a),
                        "--also",
                        str(self.b),
                        "--submit",
                        "--once",
                    ]
                ),
                0,
            )
        self.assertEqual(self.snapshot.call_count, 2)
        ids = [
            line.split()[1].rstrip(";")
            for line in output.getvalue().splitlines()
            if line.startswith("LIVE:")
        ]
        self.assertEqual(len(set(ids)), 2)
        self.assertIs(signal.getsignal(signal.SIGINT), previous)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                main(
                    [
                        "strategy",
                        "run",
                        str(self.a),
                        "--resume",
                        ids[0],
                        "--also-resume",
                        ids[1],
                        str(self.b),
                        "--submit",
                        "--once",
                    ]
                ),
                0,
            )
        self.assertEqual(len(list_instances()), 2)

    def test_invalid_group_never_updates(self):
        with redirect_stderr(io.StringIO()):
            self.assertEqual(
                main(["strategy", "run", str(self.a), "--also", str(self.b)]), 1
            )
        with self.assertRaises(ValueError), running_live(self.plans, submit=False):
            pass
        with self.assertRaises(ValueError), running_live(self.plans * 2, submit=True):
            pass
        self.account.assert_not_called()
        self.b.write_text(self.a.read_text().replace("plan_SPY", "duplicate"))
        with (
            self.assertRaisesRegex(ValueError, "disjoint"),
            running_live(self.plans, submit=True),
        ):
            pass
        self.snapshot.assert_not_called()
        self.assertEqual(list_instances(), [])

    def test_group_shutdown_joins_before_unlock(self):
        barrier = Barrier(3, timeout=4)
        self.snapshot.side_effect = lambda: (barrier.wait(), {})[1]
        with running_live(self.plans, submit=True) as group:
            barrier.wait()
            group.request_stop()
        self.assertEqual(len(group.summaries), 2)
        self.assertTrue(all(f.done() for f in group.futures.values()))
        for row in list_instances():
            with SQLiteJournal(
                row.instance_id, row.definition_hash, "account"
            ) as journal:
                self.assertEqual(
                    journal.events()[-1].kind.value, "RUN_SHUTDOWN_COMPLETED"
                )

    def test_worker_failure_stops_peers_and_propagates(self):
        self.snapshot.side_effect = RuntimeError("bad quote")
        with (
            self.assertRaises(RuntimeError),
            running_live(self.plans, submit=True) as group,
        ):
            group.wait()
        self.assertTrue(group.stop.is_set())
        with SQLiteJournal("other", "digest", "account"):
            pass

    def test_submission_gate_is_released_before_polling(self):
        from tradeplans.execution.order import OrderStatus

        gate, stop = Lock(), Event()
        order = live._LiveOrder(
            Mock(),
            journal=Mock(durable=True),
            context=Mock(),
            transport=Mock(),
            ownership=Mock(),
            gate=gate,
            service=Mock(),
            stop=stop,
        )
        phases = []
        order.reserve = lambda: phases.append(("reserve", gate.locked()))
        order.submit = lambda: phases.append(("link", gate.locked()))
        order.get_status = Mock(side_effect=[OrderStatus.WORKING, OrderStatus.FILLED])
        order.record_status = lambda status: phases.append(
            (status.value, gate.locked())
        )
        order.filled = Mock()
        order.execute(wait=lambda delay: None, shutdown_requested=stop.is_set)
        self.assertEqual(
            phases,
            [("reserve", True), ("link", True), ("WORKING", False), ("FILLED", False)],
        )
        order.filled.assert_called_once()

    def test_failed_submit_stops_queued_submission(self):
        stop = Event()
        gate = Lock()

        def order():
            return live._LiveOrder(
                Mock(),
                journal=Mock(),
                context=Mock(),
                transport=Mock(),
                ownership=Mock(),
                gate=gate,
                service=Mock(),
                stop=stop,
            )

        first, second = order(), order()
        with patch.object(
            live.SchwabOrder, "_submit_new", side_effect=RuntimeError("unknown")
        ) as submit:
            with self.assertRaises(RuntimeError):
                first._submit_new(stop.is_set)
            self.assertFalse(second._submit_new(stop.is_set))
            submit.assert_called_once()

    def test_shared_refresh(self):
        values = {"refresh_token": "prior"}
        with (
            patch.object(auth, "get_secret", side_effect=values.get),
            patch.object(auth, "set_secret", side_effect=values.__setitem__),
            patch.object(
                auth,
                "_token_request",
                return_value={
                    "access_token": "fresh",
                    "expires_in": 3600,
                    "refresh_token": "rotated",
                },
            ) as request,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            futures = [pool.submit(auth.get_access_token) for _ in range(2)]
            self.assertEqual([f.result() for f in futures], ["fresh", "fresh"])
            request.assert_called_once()
