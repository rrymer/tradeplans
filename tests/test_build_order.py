"""Broker-free build_order tests. No credentials, orders, or file writes."""
import unittest
from decimal import Decimal
from unittest.mock import Mock

from tradeplans.execution import Journal, StrategyRunner
from tradeplans.execution.action import bind_action
from tradeplans.strategy.core import OrderOutcome
from tradeplans.strategy.core import (
    Buy, Cancel, CancelScope, Close, Order, OrderInstruction, OrderKind, PriceEffect, TimeInForce,
)
from tradeplans.strategy.monitor import PlanConditionError
from tradeplans.strategy.loader import YamlDocumentLoader


PLAN = """
strategy:
  id: build_test
  name: Build order test
  streams:
    spy: {source: "SCHWAB:SPY", timeframe: quote}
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
            - {action: BUY, target: shares, sizing: 2, order: {type: LIMIT, tif: GTC,
               limit_price: {ref: spy.bid}}}
    done:
      rules: []
"""


class BuildOrderTests(unittest.TestCase):
    def setUp(self):
        self.strategy = YamlDocumentLoader().load(PLAN)
        self.action = self.strategy.entry.rules[0].actions[0]
        self.journal = Mock(spec=Journal)
        self.journal.durable = True
        self.factory = Mock(return_value=Mock(spec=Order))
        self.factory.return_value.is_restored = False
        self.factory.return_value.execute.return_value = OrderOutcome.SUCCEEDED
        self.factory.return_value.journal = self.journal
        self.runner = StrategyRunner(
            self.strategy, order_factory=self.factory, journal=self.journal
        )

    def execute(self, action, runner=None):
        runner = self.runner if runner is None else runner
        if self.factory.return_value is not None:
            self.factory.return_value.source_action = action
        return bind_action(action).act(runner.resolve_arguments(action))

    def test_builds_trade_from_declared_position_and_snapshot(self):
        self.runner._context = {"spy.bid": 503.25}
        result = self.execute(self.action)
        request, journal = self.factory.call_args.args
        self.assertIs(journal, self.journal)
        self.assertIs(result, OrderOutcome.SUCCEEDED)
        self.factory.return_value.execute.assert_called_once()
        self.assertIsInstance(request, OrderInstruction)
        self.assertIs(request.action, self.action)
        self.assertIs(request.position, self.strategy.positions["shares"])
        self.assertEqual(request.quantity, 2)
        self.assertIs(request.kind, OrderKind.LIMIT)
        self.assertIs(request.tif, TimeInForce.GTC)
        self.assertEqual(request.limit_price, Decimal("503.25"))
        self.assertIsNone(request.stop_price)
        self.assertFalse(hasattr(request, "__dict__") and "broker" in request.__dict__)

    def test_cancel_request_never_constructs_a_new_trade(self):
        action = Cancel(target="shares", scope=CancelScope.PLAN_SYMBOL)
        result = self.execute(action)
        request = self.factory.call_args.args[0]
        self.assertIs(result, OrderOutcome.SUCCEEDED)
        self.factory.return_value.execute.assert_called_once()
        self.assertIs(request.action, action)
        self.assertIs(request.cancel_scope, CancelScope.PLAN_SYMBOL)
        self.assertIsNone(request.kind)
        self.assertIsNone(request.quantity)

    def test_unknown_target_fails_before_factory(self):
        action = Buy(target="ghost", sizing=1, order=self.action.order)
        self.runner._context = {"spy.bid": 500}
        with self.assertRaisesRegex(ValueError, "Undeclared order target"):
            self.execute(action)
        self.factory.assert_not_called()

    def test_price_reference_missing_fails_closed(self):
        with self.assertRaises(PlanConditionError):
            self.execute(self.action)
        self.factory.assert_not_called()

    def test_invalid_prices_fail_before_factory(self):
        for price in (0, -1, float("nan"), float("inf"), True):
            with self.subTest(price=price):
                self.runner._context = {"spy.bid": price}
                with self.assertRaises(PlanConditionError):
                    self.execute(self.action)
        self.factory.assert_not_called()

    def test_trade_and_cancel_do_not_accept_wrong_position(self):
        from tradeplans.strategy.core import EquityPosition, Equity
        position = EquityPosition(alias="different", symbol=Equity("SPY"))
        with self.assertRaisesRegex(ValueError, "alias"):
            OrderInstruction(
                action=Cancel(target="shares"), position=position,
                cancel_scope=CancelScope.PLAN_POSITION,
            )

    def test_order_request_is_immutable(self):
        from dataclasses import FrozenInstanceError
        self.runner._context = {"spy.bid": 500}
        self.execute(self.action)
        request = self.factory.call_args.args[0]
        with self.assertRaises(FrozenInstanceError):
            request.quantity = 500

    def test_close_without_quantity_requires_later_reconciliation(self):
        from tradeplans.strategy.core import OrderSpec
        action = Close(target="shares", order=OrderSpec(OrderKind.MARKET, TimeInForce.DAY))
        self.execute(action)
        request = self.factory.call_args.args[0]
        self.assertIsNone(request.quantity)
        self.assertIsNone(request.limit_price)

    def test_factory_error_is_propagated_without_submission(self):
        self.runner._context = {"spy.bid": 500}
        self.factory.side_effect = RuntimeError("No authorized adapter")
        with self.assertRaisesRegex(RuntimeError, "No authorized adapter"):
            self.execute(self.action)

    def test_factory_must_return_a_concrete_handle(self):
        self.runner._context = {"spy.bid": 500}
        self.factory.return_value = None
        with self.assertRaisesRegex(TypeError, "return an Order"):
            self.execute(self.action)

    def test_order_factory_must_use_exact_same_journal(self):
        self.runner._context = {"spy.bid": 500}
        self.factory.return_value.journal = Mock(spec=Journal)
        with self.assertRaisesRegex(ValueError, "mismatched journal or action"):
            self.execute(self.action)

    def test_build_order_fails_without_journal_before_factory(self):
        runner = StrategyRunner(self.strategy, order_factory=self.factory)
        runner._context = {"spy.bid": 500}
        with self.assertRaisesRegex(RuntimeError, "durable journal"):
            self.execute(self.action, runner)
        self.factory.assert_not_called()

    def test_no_factory_still_blocks_live_execution(self):
        runner = StrategyRunner(self.strategy, journal=self.journal)
        runner._context = {"spy.bid": 500}
        with self.assertRaisesRegex(RuntimeError, "No order factory"):
            self.execute(self.action, runner)


if __name__ == "__main__":
    unittest.main()
