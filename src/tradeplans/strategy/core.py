"""Immutable, broker-independent TradePlan v2 contracts.

This module deliberately coexists with the legacy contracts.TradePlan graph
until its parser is migrated. No broker I/O or runtime execution belongs here.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
import math
from types import MappingProxyType
from typing import Any, ClassVar, Mapping

from tradeplans.strategy.contracts import Equity, Expression, Option, Stream


def _nonempty(value: str, label: str) -> None:
    if type(value) is not str or not value.strip():
        raise ValueError(f"{label} must be a nonempty string")


def _metadata(identifier: int | None, name: str | None) -> None:
    if identifier is not None and type(identifier) is not int:
        raise TypeError("id must be an integer, not bool or string")
    if name is not None:
        _nonempty(name, "name")


def _frozen_mapping(value: Mapping[str, Any]) -> Mapping[str, Any]:
    return MappingProxyType(dict(value))


class Repeat(str, Enum):
    ONCE = "ONCE"
    ON_FALSE = "ON_FALSE"
    ALWAYS = "ALWAYS"


@dataclass(frozen=True, kw_only=True)
class PositionDefinition(ABC):
    """A named set of instruments, never a mutable broker holding."""

    alias: str
    parameters: Mapping[str, Any] = field(default_factory=dict, hash=False)

    def __post_init__(self) -> None:
        _nonempty(self.alias, "position alias")
        if not isinstance(self.parameters, Mapping):
            raise TypeError("Position parameters must be a mapping")
        for key, value in self.parameters.items():
            _nonempty(key, "position parameter name")
            if "." in key or type(value) not in (int, float, bool, str) or (type(value) is float and not math.isfinite(value)):
                raise ValueError("Position parameters require undotted names and finite scalar values")
        object.__setattr__(self, "parameters", _frozen_mapping(self.parameters))

    @property
    @abstractmethod
    def symbols(self) -> tuple[Equity | Option, ...]:
        """Instruments belonging to the declared position."""


@dataclass(frozen=True, kw_only=True)
class EquityPosition(PositionDefinition):
    symbol: Equity

    def __post_init__(self) -> None:
        super().__post_init__()
        if not isinstance(self.symbol, Equity):
            raise TypeError("EquityPosition requires an Equity symbol")

    @property
    def symbols(self) -> tuple[Equity, ...]:
        return (self.symbol,)


class LegSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


@dataclass(frozen=True)
class OptionLeg:
    contract: Option
    side: LegSide
    ratio: int = 1
    name: str | None = None
    parameters: Mapping[str, Any] = field(default_factory=dict, hash=False)

    def __post_init__(self) -> None:
        if not isinstance(self.contract, Option):
            raise TypeError("OptionLeg.contract must be an Option")
        if not isinstance(self.side, LegSide):
            raise TypeError("OptionLeg.side must be a LegSide")
        if type(self.ratio) is not int or self.ratio <= 0:
            raise ValueError("OptionLeg.ratio must be a positive integer")
        if self.name is not None:
            _nonempty(self.name, "leg name")
            if "." in self.name:
                raise ValueError("Leg names must not contain dots")
        if not isinstance(self.parameters, Mapping):
            raise TypeError("Leg parameters must be a mapping")
        if self.parameters and self.name is None:
            raise ValueError("Leg parameters require a named leg")
        for key, value in self.parameters.items():
            _nonempty(key, "leg parameter name")
            if "." in key or type(value) not in (int, float, bool, str) or (type(value) is float and not math.isfinite(value)):
                raise ValueError("Leg parameters require undotted names and finite scalar values")
        object.__setattr__(self, "parameters", _frozen_mapping(self.parameters))


@dataclass(frozen=True, kw_only=True)
class OptionsPosition(PositionDefinition):
    legs: tuple[OptionLeg, ...]

    def __post_init__(self) -> None:
        super().__post_init__()
        object.__setattr__(self, "legs", tuple(self.legs))
        if not self.legs:
            raise ValueError("OptionsPosition requires at least one leg")
        if not all(isinstance(leg, OptionLeg) for leg in self.legs):
            raise TypeError("OptionsPosition legs must be OptionLeg instances")
        names = [leg.name for leg in self.legs if leg.name is not None]
        if len(names) != len(set(names)):
            raise ValueError("Duplicate option leg name")
        underlyings = {leg.contract.underlying.name for leg in self.legs}
        if len(underlyings) != 1:
            raise ValueError("OptionsPosition must have one underlying")

    @property
    def symbols(self) -> tuple[Option, ...]:
        return tuple(leg.contract for leg in self.legs)


class OnFailure(str, Enum):
    ACCEPT = "ACCEPT"
    SUSPEND = "SUSPEND"


class ActionOutcome(str, Enum):
    """Memberless base: concrete outcome enums define success semantics."""

    @property
    def succeeded(self) -> bool:
        raise NotImplementedError


class RunOutcome(ActionOutcome):
    """Generic action results interpreted by the strategy runner."""

    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    ADVANCE = "ADVANCE"
    UNRESOLVED = "UNRESOLVED"

    @property
    def succeeded(self) -> bool:
        return self in (RunOutcome.SUCCEEDED, RunOutcome.ADVANCE)


class OrderOutcome(ActionOutcome):
    SUCCEEDED = "SUCCEEDED"
    REJECTED = "REJECTED"
    CANCELED = "CANCELED"
    EXPIRED = "EXPIRED"
    ALREADY_FILLED = "ALREADY_FILLED"
    NO_TARGET = "NO_TARGET"
    SHUTDOWN = "SHUTDOWN"

    @property
    def succeeded(self) -> bool:
        return self is OrderOutcome.SUCCEEDED


class Action(ABC):
    """Stateless instruction. Runtime eligibility belongs to the runner."""

    def act(self, arguments: Any = None) -> ActionOutcome:
        """Execute this action; concrete runtime implementations are bound separately."""
        raise NotImplementedError(f"{self.verb}.act is not implemented")

    @property
    @abstractmethod
    def verb(self) -> str:
        """Action identifier for serialization and dispatch."""


@dataclass(frozen=True, kw_only=True)
class NamedAction(Action):
    on_failure: OnFailure = OnFailure.SUSPEND
    id: int | None = None
    name: str | None = None

    def __post_init__(self) -> None:
        _metadata(self.id, self.name)
        if not isinstance(self.on_failure, OnFailure):
            raise TypeError("on_failure must be OnFailure")


@dataclass(frozen=True, kw_only=True)
class Advance(NamedAction):
    """Progression to the enclosing step's destination; no action-specific arguments."""

    verb: ClassVar[str] = "ADVANCE"


class OrderKind(str, Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    STOP = "STOP"
    STOP_LIMIT = "STOP_LIMIT"


class TimeInForce(str, Enum):
    DAY = "DAY"
    GTC = "GTC"
    IOC = "IOC"
    FOK = "FOK"


class PriceEffect(str, Enum):
    CREDIT = "CREDIT"
    DEBIT = "DEBIT"


@dataclass(frozen=True)
class OrderSpec:
    kind: OrderKind
    tif: TimeInForce
    limit_price: Expression | None = None
    stop_price: Expression | None = None
    price_effect: PriceEffect | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, OrderKind) or not isinstance(self.tif, TimeInForce):
            raise TypeError("kind and tif must be order enums")
        if (self.limit_price is not None) != (self.kind in {OrderKind.LIMIT, OrderKind.STOP_LIMIT}):
            raise ValueError("Limit price required only for LIMIT or STOP_LIMIT")
        if (self.stop_price is not None) != (self.kind in {OrderKind.STOP, OrderKind.STOP_LIMIT}):
            raise ValueError("Stop price required only for STOP or STOP_LIMIT")
        for item in (self.limit_price, self.stop_price):
            if item is not None and not isinstance(item, Expression):
                raise TypeError("Order prices must be Expressions")
        if self.price_effect is not None and not isinstance(self.price_effect, PriceEffect):
            raise TypeError("price_effect must be CREDIT or DEBIT")


@dataclass(frozen=True, kw_only=True)
class Trade(NamedAction, ABC):
    target: str
    order: OrderSpec
    quantity: int | Expression | None = None
    sizing: int | Expression | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        _nonempty(self.target, "trade target")
        if not isinstance(self.order, OrderSpec):
            raise TypeError("Trade order must be an OrderSpec")
        for name, value in (("quantity", self.quantity), ("sizing", self.sizing)):
            if value is not None and not isinstance(value, Expression) and (type(value) is not int or value <= 0):
                raise ValueError(f"{name} must be a positive integer")
        if self.quantity is not None and self.sizing is not None:
            raise ValueError("Specify sizing for entry or quantity for closing, not both")


@dataclass(frozen=True, kw_only=True)
class Buy(Trade):
    verb: ClassVar[str] = "BUY"


@dataclass(frozen=True, kw_only=True)
class Sell(Trade):
    verb: ClassVar[str] = "SELL"


@dataclass(frozen=True, kw_only=True)
class Open(Trade):
    verb: ClassVar[str] = "OPEN"


@dataclass(frozen=True, kw_only=True)
class Close(Trade):
    verb: ClassVar[str] = "CLOSE"


class CancelScope(str, Enum):
    PLAN_POSITION = "PLAN_POSITION"
    PLAN_SYMBOL = "PLAN_SYMBOL"


@dataclass(frozen=True, kw_only=True)
class Cancel(NamedAction):
    target: str
    scope: CancelScope = CancelScope.PLAN_POSITION
    verb: ClassVar[str] = "CANCEL"

    def __post_init__(self) -> None:
        super().__post_init__()
        _nonempty(self.target, "cancel target")
        if not isinstance(self.scope, CancelScope):
            raise TypeError("scope must be CancelScope")


@dataclass(frozen=True, kw_only=True)
class Adopt(NamedAction):
    """Attribute existing account exposure without placing an order."""
    target: str
    quantity: int | Expression
    verb: ClassVar[str] = "ADOPT"

    def __post_init__(self) -> None:
        super().__post_init__()
        _nonempty(self.target, "adoption target")
        if not isinstance(self.quantity, Expression) and (type(self.quantity) is not int or self.quantity <= 0):
            raise ValueError("ADOPT requires a positive integer quantity")
        if self.on_failure is not OnFailure.SUSPEND:
            raise ValueError("ADOPT failure must suspend")


@dataclass(frozen=True, kw_only=True)
class Log(NamedAction):
    message: str
    verb: ClassVar[str] = "LOG"

    def __post_init__(self) -> None:
        super().__post_init__()
        _nonempty(self.message, "log message")


@dataclass(frozen=True, kw_only=True)
class Rule:
    condition: Expression
    actions: tuple[Action, ...]
    repeat: Repeat
    id: int | None = None
    name: str | None = None

    def __post_init__(self) -> None:
        _metadata(self.id, self.name)
        if not isinstance(self.repeat, Repeat):
            raise TypeError("rule repeat must be Repeat.ONCE, ON_FALSE, or ALWAYS")
        if not isinstance(self.condition, Expression):
            raise TypeError("condition must be an Expression")
        object.__setattr__(self, "actions", tuple(self.actions))
        if not self.actions or not all(isinstance(a, Action) for a in self.actions):
            raise ValueError("Rule needs at least one Action")
        if any(isinstance(a, Advance) for a in self.actions[:-1]):
            raise ValueError("ADVANCE must be the final action")


@dataclass(frozen=True, kw_only=True)
class StrategyStep:
    key: str
    rules: tuple[Rule, ...]
    destination: str | None = None
    id: int | None = None
    name: str | None = None

    def __post_init__(self) -> None:
        _nonempty(self.key, "step key")
        _metadata(self.id, self.name)
        if self.destination is not None:
            _nonempty(self.destination, "destination")
        object.__setattr__(self, "rules", tuple(self.rules))
        if not all(isinstance(rule, Rule) for rule in self.rules):
            raise TypeError("rules must be Rule instances")
        if self.destination is None and any(
            isinstance(a, Advance) for r in self.rules for a in r.actions
        ):
            raise ValueError("ADVANCE requires a destination")

    @property
    def is_terminal(self) -> bool:
        """A step with no destination completes its strategy instance."""
        return self.destination is None


@dataclass(frozen=True)
class ValidationReport:
    errors: tuple[str, ...] = ()

    @property
    def valid(self) -> bool:
        return not self.errors

    def raise_for_errors(self) -> None:
        if self.errors:
            raise ValueError("\n".join(self.errors))


def _check_ids(items: tuple[Any, ...], path: str, ordered: bool, errors: list[str]) -> None:
    effective = [getattr(item, "id", None) if getattr(item, "id", None) is not None else index for index, item in enumerate(items)]
    if len(set(effective)) != len(effective):
        errors.append(f"{path}: duplicate effective IDs {effective}")
    if ordered and any(a >= b for a, b in zip(effective, effective[1:])):
        errors.append(f"{path}: effective IDs must increase in list order: {effective}")


def _check_names(items: tuple[Any, ...], path: str, errors: list[str]) -> None:
    names = [getattr(item, "name", None) for item in items if getattr(item, "name", None) is not None]
    if len(names) != len(set(names)):
        errors.append(f"{path}: duplicate names")


@dataclass(frozen=True, kw_only=True)
class Strategy:
    id: str
    name: str
    entry: StrategyStep
    steps: Mapping[str, StrategyStep]
    positions: Mapping[str, PositionDefinition]
    streams: tuple[Stream, ...] = ()
    version: int = 1
    parameters: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _nonempty(self.id, "strategy id")
        _nonempty(self.name, "strategy name")
        if type(self.version) is not int or self.version < 0:
            raise ValueError("version must be a nonnegative integer")
        object.__setattr__(self, "steps", _frozen_mapping(self.steps))
        object.__setattr__(self, "positions", _frozen_mapping(self.positions))
        object.__setattr__(self, "parameters", _frozen_mapping(self.parameters))
        object.__setattr__(self, "streams", tuple(self.streams))
        if not self.positions:
            raise ValueError("trading strategy requires declared positions")
        if not self.steps:
            raise ValueError("strategy requires steps")
        if not isinstance(self.entry, StrategyStep):
            raise TypeError("entry must resolve to a StrategyStep")
        if not any(step is self.entry for step in self.steps.values()):
            raise ValueError("entry must be one of the declared StrategyStep objects")
        for key, step in self.steps.items():
            if key != step.key:
                raise ValueError(f"step mapping key {key!r} differs from {step.key!r}")
            if step.destination is not None and step.destination not in self.steps:
                raise ValueError(f"{key}: unknown destination {step.destination!r}")
        for alias, position in self.positions.items():
            if alias != position.alias:
                raise ValueError(f"position mapping key {alias!r} differs from {position.alias!r}")
        if not all(isinstance(stream, Stream) for stream in self.streams):
            raise TypeError("streams must be Stream instances")
        if len({stream.alias for stream in self.streams}) != len(self.streams):
            raise ValueError("duplicate stream aliases")
        if not self.entry.rules:
            raise ValueError("entry cannot be a terminal step")
        # The topology is acyclic. Unreachable declarations are allowed.
        visited: set[str] = set()
        active: set[str] = set()

        def walk(key: str) -> None:
            if key in active:
                raise ValueError(f"cycle in strategy steps at {key!r}")
            if key in visited:
                return
            active.add(key)
            destination = self.steps[key].destination
            if destination is not None:
                walk(destination)
            active.remove(key)
            visited.add(key)

        for key in self.steps:
            walk(key)

    def parameter_context(self) -> dict[str, Any]:
        context = {f"parameters.{key}": value for key, value in self.parameters.items()}
        for alias, position in self.positions.items():
            context.update({f"positions.{alias}.parameters.{key}": value
                            for key, value in position.parameters.items()})
            if isinstance(position, OptionsPosition):
                for leg in position.legs:
                    if leg.name is not None:
                        context.update({f"positions.{alias}.legs.{leg.name}.parameters.{key}": value
                                        for key, value in leg.parameters.items()})
        return context

    def validate_rules(self, *, check_style: bool = True) -> ValidationReport:
        """Validate actions/refs; optionally lint authored ID order and names.

        Duplicate effective IDs are always unsafe because they make event
        locators ambiguous. Style checks are a separate, user-invoked pass.
        """
        errors: list[str] = []
        steps = tuple(self.steps.values())
        _check_ids(steps, "steps", False, errors)
        if check_style:
            _check_names(steps, "steps", errors)
        for step in steps:
            _check_ids(step.rules, f"{step.key}.rules", check_style, errors)
            if check_style:
                _check_names(step.rules, f"{step.key}.rules", errors)
            for index, rule in enumerate(step.rules):
                path = f"{step.key}.rule[{index}].actions"
                _check_ids(rule.actions, path, check_style, errors)
                if check_style:
                    _check_names(rule.actions, path, errors)
                for action in rule.actions:
                    if isinstance(action, (Trade, Cancel, Adopt)) and action.target not in self.positions:
                        errors.append(f"{path}: undeclared position {action.target!r}")
                    if isinstance(action, Adopt) and (step.key != self.entry.key or rule.repeat is not Repeat.ONCE):
                        errors.append(f"{path}: ADOPT requires an ONCE entry rule")
                    if isinstance(action, Trade):
                        if (action.order.kind is OrderKind.LIMIT
                            and action.order.tif is TimeInForce.DAY
                            and rule.repeat is Repeat.ONCE):
                            errors.append(f"{path}: LIMIT + DAY + ONCE cannot safely rearm")
                    if isinstance(action, Open) and not isinstance(self.positions.get(action.target), OptionsPosition):
                        errors.append(f"{path}: OPEN requires an options position")
                    if isinstance(action, (Buy, Sell, Open)) and action.sizing is None:
                        errors.append(f"{path}: entry action requires sizing")
                    if isinstance(action, Close) and action.sizing is not None:
                        errors.append(f"{path}: CLOSE uses quantity, not sizing")
        # Reference paths are statically checked, not resolved from the broker.
        stream_aliases = {stream.alias for stream in self.streams}
        parameter_context = self.parameter_context()
        for step in steps:
            for rule_index, rule in enumerate(step.rules):
                expressions = [rule.condition]
                for action in rule.actions:
                    expressions.extend(action_expressions(action))
                for reference in set().union(*(expr.references() for expr in expressions)):
                    parts = reference.split(".")
                    if len(parts) == 2 and parts[0] == "parameters":
                        if parts[1] not in self.parameters or type(self.parameters[parts[1]]) not in (int, float, bool, str):
                            errors.append(f"Unknown or non-scalar parameter {reference!r}")
                    elif len(parts) == 6 and parts[0] == "positions" and parts[2] == "legs" and parts[4] == "parameters":
                        if reference not in parameter_context:
                            errors.append(f"{step.key}.rule[{rule_index}]: unknown leg parameter {reference!r}")
                    elif len(parts) == 4 and parts[0] == "positions" and parts[2] == "parameters":
                        position = self.positions.get(parts[1])
                        if position is None or parts[3] not in position.parameters:
                            errors.append(f"{step.key}.rule[{rule_index}]: unknown position parameter {reference!r}")
                    elif len(parts) == 4 and parts[:2] == ["account", "positions"]:
                        if parts[2] not in self.positions or parts[3] not in {"quantity", "is_flat"}:
                            errors.append(f"{step.key}.rule[{rule_index}]: unknown account reference {reference!r}")
                    elif len(parts) == 3 and parts[0] == "positions":
                        alias, attribute = parts[1:]
                        position = self.positions.get(alias)
                        valid_attributes = {"quantity", "is_flat", "pnl", "market_value"}
                        if (position is None or attribute not in valid_attributes):
                            errors.append(
                                f"{step.key}.rule[{rule_index}]: unknown position reference {reference!r}"
                            )
                    elif len(parts) == 2 and parts[0] in stream_aliases:
                        if parts[1] not in {"close", "ask", "bid", "mark"}:
                            errors.append(
                                f"{step.key}.rule[{rule_index}]: unknown stream field {reference!r}"
                            )
                    else:
                        errors.append(
                            f"{step.key}.rule[{rule_index}]: unknown reference {reference!r}"
                        )
        return ValidationReport(tuple(errors))

    def __str__(self) -> str:
        from tradeplans.strategy.formatting import format_strategy
        return format_strategy(self)

def action_expressions(action: Action) -> tuple[Expression, ...]:
    values = [getattr(action, "quantity", None), getattr(action, "sizing", None)]
    order = getattr(action, "order", None)
    if order is not None:
        values.extend((order.limit_price, order.stop_price))
    return tuple(value for value in values if isinstance(value, Expression))


class DocumentLoader(ABC):
    """Marshals source text to the immutable v2 Strategy; never uses a broker."""

    @abstractmethod
    def load(self, source: str) -> Strategy:
        """Read, marshal, and structurally validate a strategy."""


# Legacy imports resolve lazily to avoid coupling strategy loading to execution.
def __getattr__(name: str):
    if name in ("Order", "OrderInstruction", "OrderStatus"):
        from tradeplans.execution import order
        return getattr(order, name)
    raise AttributeError(name)
