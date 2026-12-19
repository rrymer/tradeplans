"""V2 contract tests; no network or broker dependency."""
from datetime import datetime, timezone
from decimal import Decimal

import unittest

from tradeplans.strategy.contracts import Stream, Equity, Literal, Option, OptionRight, SettlementType, ExerciseType
from tradeplans.strategy.core import (
    Advance, Buy, Cancel, Close, EquityPosition, LegSide, Log,
    Open, OptionLeg, OptionsPosition, OrderKind, OrderSpec, PriceEffect,
    Repeat, Rule, Strategy, StrategyStep, TimeInForce,
)


def equity_plan(*, manage_rules=None, steps=None):
    symbol = Equity("XYZ")
    position = EquityPosition(alias="short_xyz", symbol=symbol)
    if steps is None:
        manage = StrategyStep(key="manage", rules=tuple(manage_rules if manage_rules is not None else (rule(Log(message="noop")),)), destination="done")
        done = StrategyStep(key="done", rules=())
        steps = {"manage": manage, "done": done}
    return Strategy(
        id="test-strategy", name="test", entry=steps["manage"], steps=steps,
        positions={"short_xyz": position},
        streams=(Stream("xyz", "SCHWAB:XYZ", "quote"),),
    )


def rule(*actions, rid=None, name=None, repeat=Repeat.ONCE):
    return Rule(condition=Literal(True), actions=actions, repeat=repeat, id=rid, name=name)


def market():
    return OrderSpec(kind=OrderKind.MARKET, tif=TimeInForce.DAY)


def limit(tif):
    return OrderSpec(kind=OrderKind.LIMIT, tif=tif, limit_price=Literal(102))



class CoreContractTests(unittest.TestCase):
    def test_empty_metadata_is_optional_and_advance_has_no_arguments(self):
        plan = equity_plan(manage_rules=(rule(Advance()),))
        assert plan.validate_rules().valid
        assert Advance().verb == "ADVANCE"
        with self.assertRaises(TypeError):
            Advance(repeat=Repeat.ONCE)
        self.assertEqual(Advance(name="go").name, "go")


    def test_one_active_step_uses_resolved_entry_and_rejects_bad_destinations(self):
        plan = equity_plan()
        assert plan.entry is plan.steps["manage"]
        with self.assertRaisesRegex(ValueError, "unknown destination"):
            equity_plan(steps={
                "manage": StrategyStep(key="manage", rules=(), destination="missing"),
            })
        with self.assertRaisesRegex(ValueError, "entry must"):
            Strategy(
                id="x", name="x", entry=StrategyStep(key="manage", rules=()),
                steps={"manage": StrategyStep(key="manage", rules=())},
                positions=plan.positions,
            )


    def test_rules_are_ordered_and_optional_numeric_ids_validate_without_reordering(self):
        good = equity_plan(manage_rules=(
            rule(Log(message="first"), rid=10, name="first"),
            rule(Log(message="second"), rid=20, name="second"),
        ))
        assert good.validate_rules().valid
        assert [r.name for r in good.steps["manage"].rules] == ["first", "second"]
        bad = equity_plan(manage_rules=(
            rule(Log(message="first"), rid=20, name="same"),
            rule(Log(message="second"), rid=10, name="same"),
        ))
        errors = " ".join(bad.validate_rules().errors)
        assert "increase" in errors and "duplicate names" in errors


    def test_implicit_and_explicit_id_collision_is_detected(self):
        r = rule(
            Log(message="a", id=1),
            Log(message="b"),
        )
        report = equity_plan(manage_rules=(r,)).validate_rules()
        assert not report.valid
        assert "duplicate effective IDs" in " ".join(report.errors)


    def test_day_limit_once_is_a_validation_error_but_on_false_is_valid(self):
        invalid = equity_plan(manage_rules=(
            rule(Close(target="short_xyz", order=limit(TimeInForce.DAY))),
        ))
        assert "LIMIT + DAY + ONCE" in " ".join(invalid.validate_rules().errors)
        valid = equity_plan(manage_rules=(
            rule(Close(target="short_xyz", order=limit(TimeInForce.DAY)), repeat=Repeat.ON_FALSE),
        ))
        assert valid.validate_rules().valid
        assert equity_plan(manage_rules=(
            rule(Close(target="short_xyz", order=market())),
        )).validate_rules().valid


    def test_action_targets_must_reference_declared_positions(self):
        plan = equity_plan(manage_rules=(
            rule(Cancel(target="unknown")),
        ))
        assert "undeclared position" in " ".join(plan.validate_rules().errors)


    def test_advance_must_be_last_and_only_with_destination(self):
        with self.assertRaisesRegex(ValueError, "final action"):
            rule(Advance(), Log(message="late"))
        with self.assertRaisesRegex(ValueError, "requires a destination"):
            StrategyStep(key="done", rules=(rule(Advance()),))


    def test_option_position_uses_contracts_and_preserves_ratios(self):
        underlying = Equity("SPX")
        expiration = datetime(2026, 12, 18, tzinfo=timezone.utc)
        def option(name, strike):
            return Option(name=name, underlying=underlying, expiration=expiration,
                          strike=Decimal(strike), right=Option.Right.PUT,
                          multiplier=Decimal("100"), settlement_type=Option.Settlement.CASH,
                          exercise_type=Option.Exercise.EUROPEAN)
        position = OptionsPosition(alias="credit", legs=(
            OptionLeg(contract=option("SPXW_6000P", "6000"), side=LegSide.SELL),
            OptionLeg(contract=option("SPXW_5950P", "5950"), side=LegSide.BUY),
        ))
        enter = StrategyStep(key="enter", rules=(
            rule(Open(target="credit", sizing=1,
                      order=OrderSpec(kind=OrderKind.LIMIT, tif=TimeInForce.GTC,
                                      limit_price=Literal(5), price_effect=PriceEffect.CREDIT))),
        ))
        plan = Strategy(id="spread", name="spread", entry=enter, steps={"enter": enter},
                        streams=tuple(Stream(str(i), "SCHWAB:" + s.name, "quote")
                                      for i, s in enumerate(position.symbols)),
                        positions={"credit": position})
        assert plan.validate_rules().valid
        assert len(position.symbols) == 2
        with self.assertRaisesRegex(ValueError, "positive integer"):
            OptionLeg(contract=position.symbols[0], side=LegSide.SELL, ratio=0)


    def test_strategy_maps_are_immutable(self):
        plan = equity_plan()
        with self.assertRaises(TypeError):
            plan.steps["extra"] = StrategyStep(key="extra", rules=())
        with self.assertRaises(TypeError):
            plan.positions["other"] = plan.positions["short_xyz"]


    def test_option_categories_are_nested_with_legacy_imports_preserved(self):
        assert Option.Right.PUT is OptionRight.PUT
        assert Option.Settlement.CASH is SettlementType.CASH
        assert Option.Exercise.EUROPEAN is ExerciseType.EUROPEAN


if __name__ == "__main__":
    unittest.main()
