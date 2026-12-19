"""Named leg parameters and structured option identity, without network calls."""
from datetime import date
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

from tradeplans.execution.runner import StrategyRunner
from tradeplans.monitoring.strategy import observe_step, schwab_snapshot
from tradeplans.strategy.contracts import Option
from tradeplans.strategy.loader import YamlDocumentLoader
from tradeplans.strategy.resolver import (
    ContractResolver, ContractResolutionError, compose_option_symbol, decompose_option_symbol,
)
from tests.test_contract_resolver import contract, NAME

OTHER = "SPXW  261218P05950000"
PLAN = """
strategy:
  id: spread
  name: Named legs
  streams:
    quote0: {source: "SCHWAB:SPXW  261218P06000000", timeframe: quote}
    quote1: {source: "SCHWAB:SPXW  261218P05950000", timeframe: quote}
  positions:
    spread:
      type: OPTIONS
      parameters: {target_quantity: 4}
      legs:
        - name: short_put
          underlying: SPX
          root: SPXW
          right: PUT
          strike: 6000
          expiration: "2026-12-18"
          side: SELL
          parameters: {threshold: 2}
        - name: long_put
          symbol: "SPXW  261218P05950000"
          side: BUY
          parameters: {threshold: 1}
  entry: enter
  steps:
    enter:
      destination: done
      rules:
        - repeat: ONCE
          when: {op: ">", args: [{ref: positions.spread.legs.short_put.parameters.threshold}, {ref: positions.spread.legs.long_put.parameters.threshold}]}
          actions:
            - action: OPEN
              target: spread
              sizing: {ref: positions.spread.parameters.target_quantity}
              order: {type: LIMIT, tif: GTC, price_effect: CREDIT, limit_price: {ref: positions.spread.legs.short_put.parameters.threshold}}
    done:
      rules: []
"""


class LegParameterTests(TestCase):
    def load(self, source=PLAN):
        metadata = {NAME: contract(), OTHER: contract(name=OTHER, strike=Decimal("5950"))}
        return YamlDocumentLoader(resolver=ContractResolver(metadata.get)).load(source)

    def test_every_leg_needs_coverage_even_for_net_prices(self):
        with self.assertRaisesRegex(ValueError, "long_put.*missing quote.*05950000"):
            self.load(PLAN.replace("SCHWAB:" + OTHER, "SCHWAB:" + NAME))
        self.load(PLAN.replace("SCHWAB:SPXW  ", "SCHWAB:SPXW "))

    def test_named_legs_and_immutable_parameters(self):
        plan = self.load()
        short, long = plan.positions["spread"].legs
        self.assertEqual(short.name, "short_put")
        self.assertEqual(short.contract.name, NAME)
        self.assertEqual(long.contract.name, OTHER)
        self.assertEqual(short.parameters["threshold"], 2)
        self.assertEqual(long.parameters["threshold"], 1)
        with self.assertRaises(TypeError):
            short.parameters["threshold"] = 3
        self.assertIn("short_put", str(plan))

    def test_leg_parameters_in_predicates_and_orders(self):
        plan = self.load()
        fake = {"positions.spread.legs.short_put.parameters.threshold": 0}
        self.assertTrue(observe_step(plan, fake).triggered)
        runner = StrategyRunner(plan)
        runner._context = fake
        request = runner.resolve_arguments(plan.entry.rules[0].actions[0])
        self.assertEqual(request.values["quantity"], 4)
        self.assertEqual(request.values["limit_price"], Decimal("2"))
        with patch("tradeplans.brokers.schwab.api.get_positions") as positions, patch(
                "tradeplans.brokers.schwab.quotes.get_quotes") as quotes:
            snapshot = schwab_snapshot(plan, simulated_positions={})
        self.assertEqual(snapshot["positions.spread.legs.short_put.parameters.threshold"], 2)
        positions.assert_not_called()
        quotes.assert_not_called()

    def test_bad_names_parameters_and_references(self):
        for source in (
            PLAN.replace("name: long_put", "name: short_put"),
            PLAN.replace("name: long_put", "name: long.put"),
            PLAN.replace("name: long_put\n          ", ""),
            PLAN.replace("threshold: 1", "threshold: [1]"),
            PLAN.replace("legs.long_put.parameters.threshold", "legs.missing.parameters.threshold"),
            PLAN.replace("legs.long_put.parameters.threshold", "legs.long_put.parameters.missing"),
            PLAN.replace("underlying: SPX", "underlying: SPY"),
            PLAN.replace("right: PUT", "right: PUT\n          symbol: " + NAME),
            PLAN.replace('expiration: "2026-12-18"', 'expiration: "2026-02-30"'),
        ):
            with self.subTest(source=source), self.assertRaises(ValueError):
                self.load(source)

    def test_compose_and_decompose(self):
        symbol = compose_option_symbol("IBIT", "PUT", "25.125", "2026-12-31")
        self.assertEqual(symbol, "IBIT  261231P00025125")
        self.assertEqual(decompose_option_symbol(symbol),
                         ("IBIT", Option.Right.PUT, Decimal("25.125"), date(2026, 12, 31)))
        self.assertEqual(decompose_option_symbol(compose_option_symbol(
            "ABCDEF", "CALL", 1, "2027-01-15"))[0], "ABCDEF")
        for strike in (True, 0, -1, 25.0001, "NaN", "Infinity", 100000):
            with self.subTest(strike=strike), self.assertRaises(ContractResolutionError):
                compose_option_symbol("IBIT", "PUT", strike, "2026-12-31")
