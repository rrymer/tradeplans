"""Crash/reopen linked-order recovery using real SQLite and fake Schwab reads."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from tradeplans.brokers.schwab.order import SchwabOrder, build_payload
from tradeplans.execution.order import OrderInstruction
from tradeplans.execution.startup import StrategyRunnerStartup, StartupReconciliationError
from tradeplans.execution.state import EventKind, StrategyEvent
from tradeplans.store import database
from tradeplans.store.journal import SQLiteJournal
from tradeplans.strategy.loader import YamlDocumentLoader
from tests.test_strategy_order_processing import PLAN


class LinkedRecoveryTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "state.sqlite3"
        guard = patch.object(database, "legacy_db_path", return_value=self.path.with_suffix(".legacy"))
        guard.start()
        self.addCleanup(guard.stop)
        self.plan = YamlDocumentLoader().load(PLAN)
        self.action = self.plan.entry.rules[0].actions[0]
        self.transport = Mock()
        self.transport._account_hash = "account"
        self.broker = Mock()
        self.broker.reconcile.return_value = ()
        self.payload = build_payload(OrderInstruction(action=self.action,
            position=self.plan.positions["shares"], quantity=1,
            kind=self.action.order.kind, tif=self.action.order.tif))

    def session(self):
        return SQLiteJournal("instance", "hash", "account", path=self.path)

    def event(self, kind, **data):
        return StrategyEvent(kind=kind, instance_id="instance", definition_hash="hash",
                             step_key="start", action_path="start/rule[0]/action[0]",
                             invocation_id="order-invocation", data=data)

    def seed(self, linked=True):
        with self.session() as journal:
            journal.activate("start")
            journal.append(StrategyEvent(kind=EventKind.RULE_INVOKED,
                instance_id="instance", definition_hash="hash", step_key="start",
                data={"rule_index": 0, "repeat": "ONCE"}))
            journal.reserve_order(self.event(EventKind.ACTION_RESERVED, action="BUY",
                target="shares", payload=self.payload, order_id=None))
            if linked:
                journal.append(self.event(EventKind.ORDER_LINKED, order_id=42))

    def resume(self, journal):
        def restore(reservation, strategy, action, event_journal):
            return SchwabOrder.restore(reservation, strategy, action, event_journal,
                                       transport=self.transport, ownership=journal)
        return StrategyRunnerStartup(journal, self.broker).resume(
            "instance", strategy=self.plan, definition_hash="hash",
            event_journal=journal, restore_order=restore,
            observations=Mock(side_effect=AssertionError("No new market observation")))

    def test_linked_order_reconciles_without_resubmission(self):
        self.seed()
        leg = dict(self.payload["orderLegCollection"][0], legId=1)
        self.transport.get_order.return_value = {
            **self.payload, "orderId": 42, "status": "FILLED", "filledQuantity": 1,
            "orderLegCollection": [leg], "orderActivityCollection": [
                {"activityType": "EXECUTION", "executionLegs": [{"legId": 1, "quantity": 1}]}
            ]}
        with self.session() as journal:
            runner = self.resume(journal)
            self.assertIs(runner.active_action, self.action)
            self.assertEqual(runner.active_order.order_id, 42)
            runner.update()
            self.assertIsNone(runner.active_order)
            self.assertEqual(journal.owned_legs("shares"), {("EQUITY", "SPY"): 1})
            self.assertIsNone(journal.recover("instance").incomplete_rule)
        self.transport.place_order.assert_not_called()
        self.transport.cancel_order.assert_not_called()
        self.transport.get_order.assert_called_once_with(42)

    def test_shutdown_during_submission_preserves_link_and_recovery(self):
        requested = False

        def place_order(payload):
            nonlocal requested
            requested = True  # SIGINT handler only sets this flag.
            return 42

        self.transport.place_order.side_effect = place_order
        with self.session() as journal:
            def builder(instruction, event_journal, identity):
                return SchwabOrder(instruction, journal=event_journal, context=identity,
                                   transport=self.transport, ownership=journal)

            runner = StrategyRunnerStartup(journal, self.broker).start(
                "instance", strategy=self.plan, definition_hash="hash",
                event_journal=journal, order_builder=builder)
            runner.shutdown_requested = lambda: requested
            self.assertTrue(runner.update({}))
            self.assertFalse(runner.suspended)
            recovered = journal.recover("instance")
            self.assertEqual(recovered.pending_order.order_id, 42)
            self.assertEqual(recovered.incomplete_rule, ("start", 0))
            self.assertEqual([e.kind for e in journal.events()][-2:],
                             [EventKind.ACTION_RESERVED, EventKind.ORDER_LINKED])
            runner._record(EventKind.RUN_SHUTDOWN_REQUESTED)
            runner._record(EventKind.RUN_SHUTDOWN_COMPLETED)

        self.transport.place_order.assert_called_once()
        self.transport.get_order.assert_not_called()
        self.transport.cancel_order.assert_not_called()
        with self.session() as journal:
            recovered = journal.recover("instance")
            self.assertEqual(recovered.pending_order.order_id, 42)
            self.assertEqual(recovered.incomplete_rule, ("start", 0))
            runner = self.resume(journal)
            self.assertEqual(runner.active_order.order_id, 42)

    def test_unlinked_reservation_refused(self):
        self.seed(linked=False)
        with self.session() as journal:
            with self.assertRaisesRegex(StartupReconciliationError, "without a linked"):
                self.resume(journal)
        self.transport.get_order.assert_not_called()
        self.transport.place_order.assert_not_called()
