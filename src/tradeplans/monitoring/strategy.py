"""Read-only strategy preview and Schwab observation adapter."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping
from tradeplans.strategy.contracts import ConditionEvaluator
from tradeplans.strategy.core import Strategy, action_expressions
from tradeplans.strategy.evaluator import PlanConditionError, SnapshotConditionEvaluator


@dataclass(frozen=True)
class PlanObservation:
    plan_id: str
    step: str
    triggered: bool
    action: str
    next_step: str | None


def observe_step(
    strategy: Strategy,
    context: Mapping[str, Any],
    *,
    step_name: str | None = None,
    evaluator: ConditionEvaluator | None = None,
) -> PlanObservation:
    """Preview first true rule only; never execute or imply action eligibility.

    This is a stateless observation, NOT StrategyRunner. It cannot infer repeat
    disarming or outstanding order state, and therefore must not submit orders.
    """
    name = step_name or strategy.entry.key
    if name not in strategy.steps:
        raise PlanConditionError(f"Unknown strategy step: {name}")
    step = strategy.steps[name]
    evaluator = evaluator or SnapshotConditionEvaluator()
    context = {**context, **strategy.parameter_context()}
    for rule in step.rules:
        outcome = evaluator.evaluate(rule.condition, context)
        if type(outcome) is not bool:
            raise PlanConditionError(f"WHEN in {name} did not evaluate to a boolean")
        if outcome:
            verbs = ", ".join(action.verb for action in rule.actions)
            has_advance = any(action.verb == "ADVANCE" for action in rule.actions)
            return PlanObservation(
                strategy.id, name, True, verbs,
                step.destination if has_advance else None,
            )
    return PlanObservation(strategy.id, name, False, "", None)


def schwab_snapshot(strategy: Strategy, *, simulated_positions: Mapping[str, int] | None = None,
                    account_positions: Mapping[str, int] | None = None,
                    position_pnl: Mapping[str, float] | None = None,
                    read_account_positions: bool = False) -> dict[str, float | bool]:
    """Conservative read-only adapter for supported quote and equity holdings.

    This account-level snapshot is NOT plan ownership reconciliation. It must
    never be reused as a live execution authorization.
    """
    from tradeplans.brokers.schwab.api import get_positions
    from tradeplans.brokers.schwab.quotes import get_quotes, quote_price
    from tradeplans.strategy.core import EquityPosition, OptionsPosition, LegSide

    refs = {
        name for step in strategy.steps.values()
        for rule in step.rules for name in rule.condition.references()
    }
    if simulated_positions is not None:
        for step in strategy.steps.values():
            for rule in step.rules:
                for action in rule.actions:
                    for expr in action_expressions(action):
                        refs.update(expr.references())
    streams = {stream.alias: stream for stream in strategy.streams}
    result: dict[str, float | bool] = {}
    quote_requests: dict[str, tuple[str, str]] = {}
    position_requests: dict[str, tuple[str, str]] = {}
    parameters = strategy.parameter_context()
    for ref in refs:
        if ref in parameters:
            result[ref] = parameters[ref]
            continue
        if ref.startswith("account.positions."):
            _, _, alias, attr = ref.split(".")
            if attr not in ("quantity", "is_flat") or alias not in strategy.positions:
                raise PlanConditionError(f"Account observation unavailable: {ref}")
            if account_positions is not None and alias in account_positions:
                qty = account_positions[alias]
                result[ref] = qty if attr == "quantity" else qty == 0
                continue
            if not read_account_positions or account_positions is not None:
                raise PlanConditionError(f"Account observation unavailable: {ref}")
            position = strategy.positions[alias]
            if isinstance(position, EquityPosition):
                symbol = position.symbol.name
            elif (isinstance(position, OptionsPosition) and len(position.legs) == 1
                  and position.legs[0].side is LegSide.BUY and position.legs[0].ratio == 1):
                symbol = position.legs[0].contract.name
            else:
                raise PlanConditionError(f"Unsupported account position structure: {ref}")
            position_requests[ref] = (symbol.upper(), attr)
            continue
        if ref.startswith("positions."):
            parts = ref.split(".")
            if len(parts) != 3:
                raise PlanConditionError(f"Position reference must include an attribute: {ref}")
            _, alias, attr = parts
            position = strategy.positions.get(alias)
            if simulated_positions is not None:
                if position is not None and attr == "pnl":
                    qty = simulated_positions.get(alias, 0)
                    if qty == 0:
                        result[ref] = 0.0
                    elif position_pnl is not None and alias in position_pnl:
                        result[ref] = position_pnl[alias]
                    else:
                        raise PlanConditionError(f"Position P&L unavailable: {ref}")
                    continue
                if position is None or attr not in ("quantity", "is_flat"):
                    raise PlanConditionError(f"Unsupported simulated position reference: {ref}")
                qty = simulated_positions.get(alias, 0)
                result[ref] = qty if attr == "quantity" else qty == 0
                continue
            if not isinstance(position, EquityPosition):
                raise PlanConditionError(
                    f"Live preview supports only equity positions: {ref}"
                )
            if attr not in ("quantity", "is_flat"):
                raise PlanConditionError(f"Unsupported live position attribute: {ref}")
            position_requests[ref] = (position.symbol.name.upper(), attr)
            continue
        if "." not in ref:
            raise PlanConditionError(f"Unsupported live reference: {ref}")
        alias, attr = ref.rsplit(".", 1)
        stream = streams.get(alias)
        if stream is None or attr not in ("close", "bid", "ask"):
            raise PlanConditionError(f"Unsupported quote reference: {ref}")
        if stream.timeframe.lower() != "quote":
            raise PlanConditionError(f"Live {ref} requires timeframe: quote")
        if not stream.source.startswith("SCHWAB:"):
            raise PlanConditionError(f"Live {ref} requires SCHWAB source")
        quote_requests[ref] = (stream.source.removeprefix("SCHWAB:").upper(), attr)

    if position_requests:
        accounts = get_positions()
        if len(accounts) != 1 or not isinstance(accounts[0].get("securitiesAccount"), dict):
            raise PlanConditionError("Expected one complete Schwab account snapshot")
        holdings = accounts[0]["securitiesAccount"].get("positions") or []
        by_symbol: dict[str, float] = {}
        for holding in holdings:
            instrument = holding.get("instrument") or {}
            symbol = instrument.get("symbol")
            long_qty = holding.get("longQuantity", 0)
            short_qty = holding.get("shortQuantity", 0)
            if (type(symbol) is not str or
                any(type(q) not in (int, float) or not math.isfinite(q)
                    for q in (long_qty, short_qty))):
                raise PlanConditionError("Incomplete position snapshot")
            by_symbol[symbol.upper()] = by_symbol.get(symbol.upper(), 0) + long_qty - short_qty
        for ref, (symbol, attr) in position_requests.items():
            qty = by_symbol.get(symbol, 0.0)
            result[ref] = qty if attr == "quantity" else qty == 0

    if quote_requests:
        symbols = list(dict.fromkeys(symbol for symbol, _ in quote_requests.values()))
        quotes = get_quotes(symbols)
        for ref, (symbol, attr) in quote_requests.items():
            record = quotes.get(symbol)
            if attr == "close":
                price = quote_price(record)
            else:
                quote = record.get("quote") if isinstance(record, dict) else None
                price = quote.get("bidPrice" if attr == "bid" else "askPrice") if isinstance(quote, dict) else None
            if type(price) not in (int, float) or not math.isfinite(price) or price <= 0:
                raise PlanConditionError(f"Missing valid live {attr} quote for {symbol}")
            result[ref] = float(price)
    return result
