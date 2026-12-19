"""Position parameters are explicit, immutable and independent of observations."""
from datetime import datetime, timezone
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

from tradeplans.execution.runner import StrategyRunner
from tradeplans.monitoring.strategy import observe_step, schwab_snapshot
from tradeplans.strategy.contracts import Equity, Option
from tradeplans.strategy.loader import YamlDocumentLoader
from tradeplans.strategy.resolver import ContractResolver

PLAN = """
strategy:
  id: scoped
  name: Scoped parameters
  parameters: {target_quantity: 99}
  streams:
    qqq: {source: "SCHWAB:QQQ", timeframe: quote}
    quote0: {source: "SCHWAB:SPY", timeframe: quote}
  positions:
    shares:
      type: EQUITY
      symbol: SPY
      parameters: {target_quantity: 4}
    other:
      type: EQUITY
      symbol: QQQ
      parameters: {target_quantity: 2}
  entry: enter
  steps:
    enter:
      destination: done
      rules:
        - repeat: ONCE
          when: {op: "<", args: [{ref: positions.shares.quantity}, {ref: positions.shares.parameters.target_quantity}]}
          actions:
            - action: BUY
              target: shares
              sizing: {op: "-", args: [{ref: positions.shares.parameters.target_quantity}, {ref: positions.shares.quantity}]}
              order: {type: LIMIT, tif: GTC, limit_price: {ref: positions.other.parameters.target_quantity}}
    done:
      rules: []
"""


class PositionParameterTests(TestCase):
    def test_independent_scopes_and_immutable_mapping(self):
        plan = YamlDocumentLoader().load(PLAN)
        self.assertEqual(plan.parameter_context(), {
            "parameters.target_quantity": 99,
            "positions.shares.parameters.target_quantity": 4,
            "positions.other.parameters.target_quantity": 2,
        })
        with self.assertRaises(TypeError):
            plan.positions["shares"].parameters["target_quantity"] = 7
        self.assertIn("target_quantity", str(plan))

    def test_parameter_precedence_and_action_resolution(self):
        plan = YamlDocumentLoader().load(PLAN)
        snapshot = {"positions.shares.quantity": 1,
                    "positions.shares.parameters.target_quantity": 100}
        self.assertTrue(observe_step(plan, snapshot).triggered)
        self.assertFalse(observe_step(plan, {**snapshot, "positions.shares.quantity": 4}).triggered)
        runner = StrategyRunner(plan)
        runner._context = snapshot
        request = runner.resolve_arguments(plan.entry.rules[0].actions[0])
        self.assertEqual(request.values["quantity"], 3)
        self.assertEqual(request.values["limit_price"], Decimal("2"))

    def test_snapshot_resolves_parameters_without_broker_lookup(self):
        plan = YamlDocumentLoader().load(PLAN)
        with patch("tradeplans.brokers.schwab.api.get_positions") as positions, patch(
                "tradeplans.brokers.schwab.quotes.get_quotes") as quotes:
            snapshot = schwab_snapshot(plan, simulated_positions={"shares": 1})
        self.assertEqual(snapshot["positions.shares.parameters.target_quantity"], 4)
        self.assertEqual(snapshot["positions.other.parameters.target_quantity"], 2)
        positions.assert_not_called()
        quotes.assert_not_called()

    def test_unknown_and_non_scalar_parameters_fail(self):
        for source in (
            PLAN.replace("positions.shares.parameters.target_quantity", "positions.shares.parameters.missing"),
            PLAN.replace("positions.shares.parameters.target_quantity", "positions.ghost.parameters.target_quantity"),
            PLAN.replace("target_quantity: 4", "target_quantity: [4]"),
            PLAN.replace("target_quantity: 4", "target.quantity: 4"),
        ):
            with self.subTest(source=source):
                with self.assertRaises(ValueError):
                    YamlDocumentLoader().load(source)

    def test_options_inherit_parameters(self):
        symbol = "SPY   270115C00500000"
        contract = Option(name=symbol, underlying=Equity("SPY"),
                          expiration=datetime(2027, 1, 15, 21, tzinfo=timezone.utc),
                          strike=Decimal("500"), right=Option.Right.CALL,
                          multiplier=Decimal("100"), settlement_type=Option.Settlement.PHYSICAL,
                          exercise_type=Option.Exercise.AMERICAN)
        source = PLAN.replace("SCHWAB:SPY", f"SCHWAB:{symbol}").replace("type: EQUITY\n      symbol: SPY",
            'type: OPTIONS\n      legs: [{symbol: "' + symbol + '", side: BUY}]').replace("action: BUY", "action: OPEN")
        plan = YamlDocumentLoader(resolver=ContractResolver({symbol: contract}.get)).load(source)
        self.assertEqual(plan.positions["shares"].parameters["target_quantity"], 4)
        runner = StrategyRunner(plan)
        runner._context = {"positions.shares.quantity": 1}
        self.assertEqual(runner.resolve_arguments(plan.entry.rules[0].actions[0]).values["quantity"], 3)
