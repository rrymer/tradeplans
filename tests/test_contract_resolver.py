"""Offline contract resolution and inconsistency tests."""
import unittest
import tempfile
from pathlib import Path
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal

from tradeplans.strategy.contracts import (
    ExerciseType, Option, OptionRight, SettlementType, Symbol,
)
from tradeplans.strategy.resolver import ContractResolutionError, ContractResolver
from tradeplans.strategy.loader import YamlDocumentLoader
from tradeplans.strategy import get_loader
from tradeplans.strategy.semantics import TradePlanSemanticError
from tradeplans.strategy.core import Open, OptionsPosition


NAME = "SPXW  261218P06000000"


def contract(**overrides):
    values = dict(
        name=NAME, underlying=Symbol("SPX"),
        expiration=datetime(2026, 12, 18, 21, tzinfo=timezone.utc),
        strike=Decimal("6000"), right=OptionRight.PUT,
        multiplier=Decimal("100"), settlement_type=SettlementType.CASH,
        exercise_type=ExerciseType.EUROPEAN,
    )
    values.update(overrides)
    return Option(**values)


class ContractResolverTests(unittest.TestCase):
    def test_schwab_resolver_preserves_decoded_strike(self):
        from unittest.mock import patch
        from tradeplans.brokers.schwab.contracts import resolve_option
        name = "IBIT  261231P00025000"
        item = {"symbol": name, "nonStandard": False, "mini": False,
                "settlementType": "P", "exerciseType": "A", "multiplier": 100,
                "expirationDate": "2026-12-31T21:00:00Z", "strikePrice": 25,
                "putCall": "PUT"}
        with (patch("tradeplans.brokers.schwab.contracts.get_option_chain"),
              patch("tradeplans.brokers.schwab.contracts.iter_option_contracts",
                    return_value=[(None, None, None, item)])):
            self.assertEqual(ContractResolver(resolve_option).resolve(name).strike, Decimal("25"))

    def test_metadata_supplies_contract_terms(self):
        resolver = ContractResolver({NAME: contract()}.get)
        result = resolver.resolve(NAME)
        self.assertEqual(result.underlying, Symbol("SPX"))
        self.assertEqual(result.multiplier, Decimal("100"))
        self.assertEqual(result.settlement_type, SettlementType.CASH)

    def test_unresolved_and_malformed_fail_closed(self):
        resolver = ContractResolver({}.get)
        for name in (NAME, "SPXW  261218P06000001", "garbage",
                     "SPXW  261332P06000000", "SPXW  261218P00000000", ""):
            with self.subTest(name=name), self.assertRaises(ContractResolutionError):
                resolver.resolve(name)

    def test_encoded_fields_must_match_provider(self):
        mismatches = (
            {"name": "SPXW  261218P05950000"},
            {"expiration": datetime(2026, 12, 19, 21, tzinfo=timezone.utc)},
            {"strike": Decimal("5950")},
            {"right": OptionRight.CALL},
        )
        for fields in mismatches:
            with self.subTest(fields=fields):
                resolver = ContractResolver(lambda _name: contract(**fields))
                with self.assertRaises(ContractResolutionError):
                    resolver.resolve(NAME)

    def test_bad_metadata_and_provider_errors(self):
        with self.assertRaises(ContractResolutionError):
            ContractResolver(lambda name: "not a contract").resolve(NAME)

        def broken(_name):
            raise RuntimeError("provider unavailable")

        with self.assertRaisesRegex(ContractResolutionError, "lookup failed"):
            ContractResolver(broken).resolve(NAME)

    def test_full_yaml_strategy_resolves_option_legs(self):
        metadata = {NAME: contract()}
        other_name = "SPXW  261218P05950000"
        metadata[other_name] = contract(name=other_name, strike=Decimal("5950"))
        source = """
strategy:
  id: spread
  name: uat_spx_spread
  version: 1
  streams:
    spx: {source: "SCHWAB:SPX", timeframe: quote}
    quote0: {source: "SCHWAB:SPXW  261218P06000000", timeframe: quote}
    quote1: {source: "SCHWAB:SPXW  261218P05950000", timeframe: quote}
  positions:
    put_spread:
      type: OPTIONS
      legs:
        - {side: SELL, symbol: "SPXW  261218P06000000", ratio: 1}
        - {side: BUY, symbol: "SPXW  261218P05950000", ratio: 1}
  entry: enter
  steps:
    enter:
      destination: done
      rules:
        - repeat: ONCE
          when: {op: '*'}
          actions:
            - {action: OPEN, target: put_spread, sizing: 1,
               order: {type: LIMIT, tif: GTC, limit_price: 5, price_effect: CREDIT}}
    done:
      rules: []
"""
        resolver = ContractResolver(metadata.get)
        result = YamlDocumentLoader(resolver=resolver).load(source)
        position = result.positions["put_spread"]
        self.assertIsInstance(position, OptionsPosition)
        self.assertEqual(tuple(leg.contract.strike for leg in position.legs),
                         (Decimal("6000"), Decimal("5950")))
        self.assertIsInstance(result.steps["enter"].rules[0].actions[0], Open)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "spread.yaml"
            path.write_text(source, encoding="utf-8")
            by_path = get_loader(path, resolver=resolver).load()
            self.assertEqual(
                tuple(leg.contract.strike for leg in by_path.positions["put_spread"].legs),
                (Decimal("6000"), Decimal("5950")),
            )
            by_class = get_loader(path, loader=YamlDocumentLoader, resolver=resolver).load()
            self.assertEqual(by_class.id, "spread")
            with self.assertRaisesRegex(ValueError, "loader instance"):
                get_loader(path, loader=YamlDocumentLoader(), resolver=resolver)
            with self.assertRaisesRegex(TradePlanSemanticError, "requires an injected"):
                get_loader(path).load()
        with self.assertRaisesRegex(TradePlanSemanticError, "requires an injected"):
            YamlDocumentLoader().load(source)

    def test_contract_is_immutable(self):
        original = contract()
        changed = replace(original, strike=Decimal("5950"))
        self.assertEqual(original.strike, Decimal("6000"))
        with self.assertRaises(ContractResolutionError):
            ContractResolver(lambda _: changed).resolve(NAME)


if __name__ == "__main__":
    unittest.main()
