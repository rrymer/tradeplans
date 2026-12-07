"""Runtime implementations of immutable strategy action commands.

Architectural role
------------------
Compose compiled definitions with explicitly registered command behavior.
Action functions receive resolved arguments and downstream dependencies;
they never evaluate expressions, inspect a runner or mutate run state.

Pattern
-------
Command, with explicit instance composition through a class-to-function
registry. The semantic compiler constructs definitions; binding performs
no execution or external I/O.

Dependencies
------------
Domain definitions, order contracts and explicit adoption/logging services.
Order lifecycle and persistence are delegated downstream. Failures propagate
to the runner's outcome/error boundary.

Refactor status
---------------
The runner supplies resolved arguments and services. Diagnostic and
simulation executors are explicitly injected and isolated from durable
broker execution.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType, MethodType
from typing import Callable, Protocol, Mapping
from tradeplans.strategy.contracts import Expression

from tradeplans.execution.broker import ExecutionContext, OrderFactory, OrderBuilder
from tradeplans.execution.order import Order, OrderInstruction, build_order
from tradeplans.execution.state import Journal
from tradeplans.strategy.core import (
    Action, ActionOutcome, Adopt, Advance, Buy, Cancel, Close, EquityPosition,
    Log, Open, OptionsPosition, OrderOutcome, PositionDefinition, RunOutcome,
    Sell, Trade,
)


class AdoptionService(Protocol):
    """Attribute resolved holdings without submitting an order."""

    def adopt(self, action: Adopt, step: str, action_path: str,
              invocation_id: str, *, quantity: int) -> None: ...


@dataclass(frozen=True, kw_only=True)
class ActionArguments:
    """Downstream invocation inputs; no evaluator or runner reference."""

    positions: Mapping[str, PositionDefinition]
    values: Mapping[str, int | Decimal | None]
    journal: Journal | None = None
    order_factory: OrderFactory | None = None
    order_builder: OrderBuilder | None = None
    adopter: AdoptionService | None = None
    identity: ExecutionContext | None = None
    restored_order: Order | None = None
    poll_seconds: float = 5.0
    shutdown_requested: Callable[[], bool] | None = None
    order_executor: Callable[[OrderInstruction], OrderOutcome] | None = None
    log_sink: Callable[[str], None] | None = None


def trade_inputs(action: Trade) -> Mapping[str, int | Expression | None]:
    return {
        "quantity": action.sizing if action.sizing is not None else action.quantity,
        "limit_price": action.order.limit_price,
        "stop_price": action.order.stop_price,
    }


def adoption_inputs(action: Adopt) -> Mapping[str, int | Expression | None]:
    return {"quantity": action.quantity}


def no_inputs(action: Action) -> Mapping[str, int | Expression | None]:
    return {}


def advance(self: Advance, arguments: ActionArguments | None = None) -> ActionOutcome:
    """Request progression; the runner owns the actual transition."""
    return RunOutcome.ADVANCE


def log(self: Log, arguments: ActionArguments | None = None, *, logger: logging.Logger | None = None) -> ActionOutcome:
    """Emit the authored message through the supplied diagnostic logger."""
    if arguments is not None and arguments.log_sink is not None:
        arguments.log_sink(self.message)
    else:
        (logger if logger is not None else logging.getLogger(__name__)).info("%s", self.message)
    return RunOutcome.SUCCEEDED


def adopt(self: Adopt, arguments: ActionArguments) -> ActionOutcome:
    """Delegate resolved adoption to the explicitly supplied ownership service."""
    journal, adopter, identity = arguments.journal, arguments.adopter, arguments.identity
    quantity = arguments.values.get("quantity")
    if journal is None or adopter is None or identity is None:
        raise RuntimeError("ADOPT requires an explicit adoption service and execution identity")
    if type(quantity) is not int or not 0 < quantity < 2**63:
        raise ValueError("ADOPT requires a resolved positive integral int64")
    adopter.adopt(self, identity.step_key, identity.action_path,
                  identity.invocation_id, quantity=quantity)
    return RunOutcome.SUCCEEDED


def execute_instruction(instruction: OrderInstruction, arguments: ActionArguments) -> OrderOutcome:
    """Select an explicitly injected non-live executor or a durable order factory."""
    if arguments.order_executor is not None:
        if arguments.order_factory is not None or arguments.order_builder is not None or (arguments.journal is not None and arguments.journal.durable):
            raise RuntimeError("Non-live executor cannot share a durable order runtime")
        return arguments.order_executor(instruction)
    if arguments.journal is None or not arguments.journal.durable:
        raise RuntimeError("Order execution requires a durable journal")
    factory = arguments.order_factory
    if arguments.order_builder is not None:
        if factory is not None or arguments.identity is None:
            raise RuntimeError("Order builder requires one pinned execution identity")
        def factory(request, journal):
            return arguments.order_builder(request, journal, arguments.identity)
    if factory is None:
        raise RuntimeError("No order factory configured")
    options = {"poll_seconds": arguments.poll_seconds}
    if arguments.shutdown_requested is not None:
        options["shutdown_requested"] = arguments.shutdown_requested
    return build_order(instruction, factory, arguments.journal).execute(**options)


def _execute_restored(action: Action, order: Order, journal: Journal,
                      poll_seconds: float, shutdown_requested=None) -> OrderOutcome:
    """Resume only the pinned, already linked order; never rebuild it."""
    if not order.is_restored or order.source_action is not action or order.journal is not journal:
        raise ValueError("Restored order does not match action and journal")
    options = {"poll_seconds": poll_seconds}
    if shutdown_requested is not None:
        options["shutdown_requested"] = shutdown_requested
    return order.execute(**options)


def trade(self: Trade, arguments: ActionArguments) -> ActionOutcome:
    """Construct and execute an order using resolved inputs, or resume a pinned order."""
    journal = arguments.journal
    if journal is None and arguments.order_executor is None:
        raise RuntimeError("Trade requires an execution journal")
    if arguments.restored_order is not None:
        return _execute_restored(self, arguments.restored_order, journal, arguments.poll_seconds,
                                 arguments.shutdown_requested)
    position = arguments.positions.get(self.target)
    if position is None:
        raise ValueError("Undeclared order target")
    quantity = arguments.values.get("quantity")
    limit_price = arguments.values.get("limit_price")
    stop_price = arguments.values.get("stop_price")
    if isinstance(self, (Buy, Sell)) and not isinstance(position, EquityPosition):
        raise ValueError(f"{self.verb} requires an equity position")
    if isinstance(self, Open) and not isinstance(position, OptionsPosition):
        raise ValueError("OPEN requires an options position")
    if quantity is None and (not isinstance(self, Close) or
                             self.quantity is not None or self.sizing is not None):
        raise ValueError("Trade requires resolved quantity")
    if (limit_price is None) != (self.order.limit_price is None):
        raise ValueError("Limit price must match the authored order specification")
    if (stop_price is None) != (self.order.stop_price is None):
        raise ValueError("Stop price must match the authored order specification")
    instruction = OrderInstruction(
        action=self, position=position, quantity=quantity,
        kind=self.order.kind, tif=self.order.tif,
        limit_price=limit_price, stop_price=stop_price,
        price_effect=self.order.price_effect,
    )
    return execute_instruction(instruction, arguments)


def cancel(self: Cancel, arguments: ActionArguments) -> ActionOutcome:
    """Execute cancellation through the order layer."""
    journal = arguments.journal
    if journal is None and arguments.order_executor is None:
        raise RuntimeError("CANCEL requires an execution journal")
    if arguments.restored_order is not None:
        return _execute_restored(self, arguments.restored_order, journal, arguments.poll_seconds,
                                 arguments.shutdown_requested)
    position = arguments.positions.get(self.target)
    if position is None:
        raise ValueError("Undeclared order target")
    instruction = OrderInstruction(action=self, position=position, cancel_scope=self.scope)
    return execute_instruction(instruction, arguments)


ACTION_METHODS = MappingProxyType({
    Advance: advance,
    Log: log,
    Adopt: adopt,
    Buy: trade,
    Sell: trade,
    Open: trade,
    Close: trade,
    Cancel: cancel,
})


ACTION_INPUTS = MappingProxyType({
    Advance: no_inputs, Log: no_inputs, Adopt: adoption_inputs,
    Buy: trade_inputs, Sell: trade_inputs, Open: trade_inputs, Close: trade_inputs,
    Cancel: no_inputs,
})


def action_inputs(action: Action) -> Mapping[str, int | Expression | None]:
    """Declare expression inputs without evaluating them or performing I/O."""
    return ACTION_INPUTS[type(action)](action)


def bind_action(action: Action) -> Action:
    """Compose one compiled action using the exact registered concrete class.

    Bind only the runtime method; authored dataclass fields remain frozen.
    No instance-specific runtime dependencies are captured by the method.
    Unknown classes fail closed rather than inheriting an unintended command.
    """
    try:
        method = ACTION_METHODS[type(action)]
    except KeyError as exc:
        raise TypeError(f"No action implementation for {type(action).__name__}") from exc
    object.__setattr__(action, "act", MethodType(method, action))
    return action
