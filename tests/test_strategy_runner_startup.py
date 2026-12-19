"""Contract tests for recovering a runner without submitting broker orders."""

import unittest
from unittest.mock import Mock

from tradeplans.execution import (
    RecoveredInstance, StartupReconciliationError, StrategyRunnerStartup,
)
from tradeplans.strategy.loader import YamlDocumentLoader


PLAN = """
strategy:
  id: recoverable
  name: Recoverable
  streams:
    quote0: {source: "SCHWAB:SPY", timeframe: quote}
  positions:
    shares: {type: EQUITY, symbol: SPY}
  entry: enter
  steps:
    enter:
      destination: manage
      rules:
        - repeat: ONCE
          when: {op: "*", args: []}
          actions:
            - {action: LOG, message: "hello"}
    manage:
      rules:
        - repeat: ALWAYS
          when: {op: "*", args: []}
          actions:
            - {action: LOG, message: "world"}
"""


class StartupTests(unittest.TestCase):
    def setUp(self):
        self.strategy = YamlDocumentLoader().load(PLAN)
        self.record = RecoveredInstance(
            instance_id="instance-1", definition_hash="hash-1",
            active_step_key="manage", last_sequence=3,
        )
        self.journal = Mock()
        self.journal.recover.return_value = self.record
        self.broker = Mock()
        self.broker.reconcile.return_value = ()
        self.startup = StrategyRunnerStartup(self.journal, self.broker)

    def resume(self, definition_hash="hash-1"):
        return self.startup.resume(
            "instance-1", strategy=self.strategy, definition_hash=definition_hash
        )

    def test_start_creates_new_instance_with_dependencies(self):
        observations, evaluator, factory = Mock(), Mock(), Mock()
        self.journal.instance_id = "instance-1"
        self.journal.definition_hash = "hash-1"
        self.journal.durable = True
        self.journal.recover.return_value = None
        runner = self.startup.start("instance-1", strategy=self.strategy,
            definition_hash="hash-1", observations=observations, evaluator=evaluator,
            order_factory=factory, event_journal=self.journal)
        self.assertEqual(runner.active_step_key, "enter")
        self.assertIs(runner._observation_source, observations)
        self.assertIs(runner.evaluator, evaluator)
        self.assertIs(runner.order_factory, factory)
        self.assertIs(runner.journal, self.journal)
        self.journal.activate.assert_called_once()
        self.broker.reconcile.assert_called_once()

    def test_start_rejects_existing_instance(self):
        self.journal.instance_id = "instance-1"
        self.journal.definition_hash = "hash-1"
        self.journal.durable = True
        with self.assertRaisesRegex(StartupReconciliationError, "already exists"):
            self.startup.start("instance-1", strategy=self.strategy,
                definition_hash="hash-1", event_journal=self.journal)
        self.journal.activate.assert_not_called()
        self.broker.reconcile.assert_not_called()

    def test_restores_active_step_from_journal_not_entry(self):
        runner = self.resume()
        self.assertEqual(runner.active_step_key, "manage")
        self.assertEqual(runner.get_step().key, "manage")
        self.assertTrue(runner.update({}))  # Restored terminal step completes.
        self.assertEqual(runner.strategy, self.strategy)
        self.journal.recover.assert_called_once_with("instance-1")
        self.broker.reconcile.assert_called_once_with(self.record)

    def test_factory_selected_at_startup_is_injected_into_runner(self):
        factory = Mock()
        runner = self.startup.resume(
            "instance-1",
            strategy=self.strategy,
            definition_hash="hash-1",
            order_factory=factory,
        )
        self.assertIs(runner.order_factory, factory)
        factory.assert_not_called()

    def test_event_journal_is_injected_after_recovery(self):
        from tradeplans.execution import Journal
        event_journal = Mock(spec=Journal)
        runner = self.startup.resume(
            "instance-1",
            strategy=self.strategy,
            definition_hash="hash-1",
            event_journal=event_journal,
        )
        self.assertIs(runner.journal, event_journal)
        event_journal.append.assert_not_called()

    def test_missing_instance_never_becomes_fresh_entry(self):
        self.journal.recover.return_value = None
        with self.assertRaisesRegex(StartupReconciliationError, "cannot resume"):
            self.resume()
        self.broker.reconcile.assert_not_called()

    def test_definition_version_mismatch_fails_closed(self):
        with self.assertRaisesRegex(StartupReconciliationError, "definition"):
            self.resume("different-hash")
        self.broker.reconcile.assert_not_called()

    def test_unknown_persisted_step_fails_closed(self):
        self.journal.recover.return_value = RecoveredInstance(
            "instance-1", "hash-1", "deleted-step", 3
        )
        with self.assertRaisesRegex(StartupReconciliationError, "active step"):
            self.resume()
        self.broker.reconcile.assert_not_called()

    def test_unresolved_reservation_fails_closed(self):
        self.journal.recover.return_value = RecoveredInstance(
            "instance-1", "hash-1", "manage", 3, ("invocation-9",)
        )
        with self.assertRaisesRegex(StartupReconciliationError, "Unresolved"):
            self.resume()
        self.broker.reconcile.assert_not_called()

    def test_broker_discrepancy_fails_closed(self):
        self.broker.reconcile.return_value = ("missing order 42",)
        with self.assertRaisesRegex(StartupReconciliationError, "missing order 42"):
            self.resume()

    def test_wrong_instance_fails_closed(self):
        self.journal.recover.return_value = RecoveredInstance(
            "instance-other", "hash-1", "manage", 3
        )
        with self.assertRaisesRegex(StartupReconciliationError, "wrong instance"):
            self.resume()
        self.broker.reconcile.assert_not_called()


if __name__ == "__main__":
    unittest.main()
