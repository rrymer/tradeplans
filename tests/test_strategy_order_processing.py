"""Network-free lifecycle tests for the blocking process_order method."""

import unittest
from unittest.mock import Mock
from dataclasses import replace

from tradeplans.execution import Journal, StrategyRunner
from tradeplans.execution.action import bind_action
from tradeplans.strategy.core import Cancel, Order, OrderStatus, OrderOutcome
from tradeplans.strategy.loader import YamlDocumentLoader


PLAN = """
strategy:
  id: order_test
  name: order_test
  streams:
    quote0: {source: "SCHWAB:SPY", timeframe: quote}
  positions:
    shares: {type: EQUITY, symbol: SPY}
  entry: start
  steps:
    start:
      destination: done
      rules:
        - repeat: ONCE
          when: true
          actions:
            - {action: BUY, target: shares, sizing: 1,
               order: {type: MARKET, tif: DAY}}
    done:
      rules: []
"""


class FakeOrder(Order):
    def __init__(self, statuses, *, fail_reserve=False, fail_submit=False):
        journal = Mock(spec=Journal)
        journal.durable = True  # Fake committed journal for isolated offline order tests.
        journal.append.side_effect = lambda event: replace(event, sequence=1)
        super().__init__(journal=journal)
        self.statuses = iter(statuses)
        self.events = []
        self.fail_reserve = fail_reserve
        self.fail_submit = fail_submit

    @property
    def source_action(self):
        return self._action

    def get_state(self):
        self.events.append("get_status")
        return {"status": next(self.statuses)}

    def _interpret_status(self, state):
        return OrderStatus(state["status"])

    def cancel(self):
        self.events.append("cancel")

    def reserve(self):
        self.events.append("reserve")
        if self.fail_reserve:
            raise OSError("SQLite commit failed")

    def submit(self):
        self.events.append("submit")
        if self.fail_submit:
            raise TimeoutError("ambiguous broker timeout")

    def record_status(self, status):
        self.events.append(("record", status))

    def filled(self):
        self.events.append("filled")

    def rejected(self):
        self.events.append("rejected")

    def closed(self):
        self.events.append("closed")


class OrderProcessingTests(unittest.TestCase):
    def setUp(self):
        self.strategy = YamlDocumentLoader().load(PLAN)
        self.action = self.strategy.entry.rules[0].actions[0]

    def runner(self, order, action=None):
        order._action = self.action if action is None else action
        runner = StrategyRunner(self.strategy, order_factory=lambda _, journal: order,
                                journal=order.journal)
        runner.initialize_execution(instance_id="test", definition_hash="hash")
        execute = order.execute
        order.execute = lambda **kwargs: execute(**kwargs, wait=lambda _: order.events.append("wait"))
        return runner

    def test_shutdown_during_reservation_finishes_submit_before_stopping(self):
        order = FakeOrder([])
        order._action = self.action
        requested = False
        reserve = order.reserve

        def reserve_and_request():
            nonlocal requested
            reserve()
            requested = True

        order.reserve = reserve_and_request
        self.assertIs(order.execute(shutdown_requested=lambda: requested), OrderOutcome.SHUTDOWN)
        self.assertEqual(order.events, ["reserve", "submit"])

    def test_shutdown_before_reservation_prevents_submission(self):
        order = FakeOrder([])
        order._action = self.action
        self.assertIs(order.execute(shutdown_requested=lambda: True), OrderOutcome.SHUTDOWN)
        self.assertEqual(order.events, [])

    def test_shutdown_during_poll_preserves_observation(self):
        order = FakeOrder(["WORKING"])
        order._action = self.action
        requested = False
        record = order.record_status

        def record_and_request(status):
            nonlocal requested
            record(status)
            requested = True

        order.record_status = record_and_request
        self.assertIs(order.execute(shutdown_requested=lambda: requested), OrderOutcome.SHUTDOWN)
        self.assertEqual(order.events, ["reserve", "submit", "get_status", ("record", OrderStatus.WORKING)])

    def test_reservation_precedes_broker_and_full_fill(self):
        order = FakeOrder(["WORKING", "FILLED"])
        runner = self.runner(order)
        self.assertIs(runner.act(self.action), OrderOutcome.SUCCEEDED)
        self.assertEqual(order.events, [
            "reserve", "submit",
            "get_status", ("record", OrderStatus.WORKING), "wait",
            "get_status", ("record", OrderStatus.FILLED), "filled",
        ])
        self.assertFalse(runner.suspended)

    def test_partial_fill_is_observed_before_complete_fill(self):
        order = FakeOrder(["PARTIALLY_FILLED", "FILLED"])
        self.assertIs(self.runner(order).act(self.action), OrderOutcome.SUCCEEDED)
        self.assertIn(("record", OrderStatus.PARTIALLY_FILLED), order.events)
        self.assertEqual(order.events[-1], "filled")

    def test_rejected_order_returns_outcome(self):
        order = FakeOrder(["REJECTED"])
        runner = self.runner(order)
        self.assertIs(runner.act(self.action), OrderOutcome.REJECTED)
        self.assertEqual(order.events[-1], "rejected")
        self.assertTrue(runner.suspended)

    def test_cancelled_or_expired_does_not_count_as_filled(self):
        for status in ("CANCELED", "EXPIRED"):
            with self.subTest(status=status):
                order = FakeOrder([status])
                runner = self.runner(order)
                self.assertIs(runner.act(self.action), OrderOutcome(status))
                self.assertEqual(order.events[-1], "closed")
                self.assertTrue(runner.suspended)

    def test_cancel_action_succeeds_only_on_confirmed_canceled_status(self):
        action = Cancel(target="shares")
        order = FakeOrder(["PENDING_CANCEL", "CANCELED"])
        runner = self.runner(order, action)
        self.assertIs(runner.act(bind_action(action)), OrderOutcome.SUCCEEDED)
        self.assertEqual(order.events, [
            "reserve", "submit",
            "get_status", ("record", OrderStatus.PENDING_CANCEL), "wait",
            "get_status", ("record", OrderStatus.CANCELED), "closed",
        ])
        self.assertFalse(runner.suspended)

    def test_cancel_does_not_report_success_if_target_fills_or_expires(self):
        action = Cancel(target="shares")
        for status, final_event in (("FILLED", "filled"), ("EXPIRED", "closed")):
            with self.subTest(status=status):
                order = FakeOrder([status])
                runner = self.runner(order, action)
                self.assertIs(runner.act(bind_action(action)), OrderOutcome.ALREADY_FILLED if status == "FILLED" else OrderOutcome.EXPIRED)
                self.assertEqual(order.events[-1], final_event)
                self.assertTrue(runner.suspended)

    def test_cancel_rejection_is_not_success(self):
        action = Cancel(target="shares")
        order = FakeOrder(["REJECTED"])
        self.assertIs(self.runner(order, action).act(bind_action(action)), OrderOutcome.REJECTED)
        self.assertEqual(order.events[-1], "rejected")

    def test_failure_policy_controls_remaining_actions(self):
        for policy in ("accept", "suspend"):
            with self.subTest(policy=policy):
                plan = PLAN.replace(
                    "- {action: BUY, target: shares, sizing: 1,\n               order: {type: MARKET, tif: DAY}}",
                    f"- {{action: CANCEL, target: shares, on_failure: {policy}}}\n"
                    "            - {action: ADVANCE}",
                )
                strategy = YamlDocumentLoader().load(plan)
                order = FakeOrder(["FILLED"])
                order._action = strategy.entry.rules[0].actions[0]
                runner = StrategyRunner(strategy, order_factory=lambda *_: order,
                                        journal=order.journal)
                runner.initialize_execution(instance_id="test", definition_hash="hash")
                runner.update({})
                self.assertEqual(runner.suspended, policy == "suspend")
                self.assertEqual(runner.active_step_key, "start" if policy == "suspend" else "done")

    def test_accept_does_not_override_uncertainty(self):
        plan = PLAN.replace("sizing: 1,", "sizing: 1, on_failure: accept,")
        strategy = YamlDocumentLoader().load(plan)
        order = FakeOrder([], fail_submit=True)
        order._action = strategy.entry.rules[0].actions[0]
        runner = StrategyRunner(strategy, order_factory=lambda *_: order,
                                journal=order.journal)
        runner.initialize_execution(instance_id="test", definition_hash="hash")
        with self.assertRaises(TimeoutError):
            runner.update({})
        self.assertTrue(runner.suspended)

    def test_submission_uncertainty_suspends_without_retry(self):
        order = FakeOrder([], fail_submit=True)
        runner = self.runner(order)
        with self.assertRaisesRegex(TimeoutError, "ambiguous"):
            runner.act(self.action)
        self.assertEqual(order.events, ["reserve", "submit"])
        self.assertTrue(runner.suspended)
        self.assertIn("BUY failed", runner.suspend_reason)
        with self.assertRaisesRegex(RuntimeError, "Strategy suspended"):
            runner.update({})
        self.assertEqual(order.events, ["reserve", "submit"])

    def test_unknown_status_suspends(self):
        order = FakeOrder(["INDETERMINATE"])
        runner = self.runner(order)
        with self.assertRaisesRegex(ValueError, "INDETERMINATE"):
            runner.act(self.action)
        self.assertTrue(runner.suspended)
        self.assertEqual(order.events, [
            "reserve", "submit", "get_status",
        ])

    def test_broker_status_read_failure_suspends(self):
        order = FakeOrder([])
        runner = self.runner(order)
        with self.assertRaises(StopIteration):
            runner.act(self.action)
        self.assertTrue(runner.suspended)

    def test_reservation_failure_prevents_submission(self):
        order = FakeOrder([], fail_reserve=True)
        runner = self.runner(order)
        with self.assertRaisesRegex(OSError, "SQLite commit failed"):
            runner.act(self.action)
        self.assertEqual(order.events, ["reserve"])

    def test_without_factory_order_submission_is_unavailable(self):
        runner = StrategyRunner(self.strategy)
        with self.assertRaisesRegex(RuntimeError, "durable journal"):
            runner.act(self.action)


if __name__ == "__main__":
    unittest.main()
