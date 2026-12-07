"""Startup boundary for recovering a strategy before constructing its runner.

This is a contract-level slice, not a broker reconciliation implementation.
Only a concrete SQLite journal and Schwab reconciler can establish live safety.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from tradeplans.strategy.contracts import ConditionEvaluator
from tradeplans.strategy.core import Strategy
from tradeplans.execution.order import Order, OrderInstruction
from tradeplans.execution.runner import StrategyRunner
from tradeplans.execution.action import AdoptionService
from tradeplans.execution.broker import OrderBuilder
from tradeplans.execution.state import Journal, StdoutJournal


class StartupReconciliationError(RuntimeError):
    """Saved strategy state cannot safely be resumed."""


@dataclass(frozen=True)
class ReservedOrder:
    """Persisted reservation, not a new authorization to submit."""
    invocation_id: str
    step_key: str
    action_path: str
    action: str
    target: str
    payload: Mapping[str, Any]
    order_id: int | None


@dataclass(frozen=True)
class RecoveredInstance:
    """Journal-derived state. Never infer a missing instance as a fresh one."""

    instance_id: str
    definition_hash: str
    active_step_key: str
    last_sequence: int
    unresolved_invocations: tuple[str, ...] = ()
    invoked_rules: tuple[tuple[str, int], ...] = ()
    rearmed_rules: tuple[tuple[str, int], ...] = ()
    incomplete_rule: tuple[str, int] | None = None
    pending_order: ReservedOrder | None = None

    def __post_init__(self) -> None:
        if not self.instance_id or not self.definition_hash or not self.active_step_key:
            raise ValueError("Recovery identifiers and active step are required")
        if type(self.last_sequence) is not int or self.last_sequence < 0:
            raise ValueError("last_sequence must be nonnegative")
        object.__setattr__(self, "unresolved_invocations", tuple(self.unresolved_invocations))


class RecoveryJournal(Protocol):
    """Read-only projection/replay API, eventually provided by SQLite."""

    def recover(self, instance_id: str) -> RecoveredInstance | None: ...


class BrokerReconciler(Protocol):
    """Establish broker evidence against the full recovered journal history.

    Implementations must check ownership, known orders/fills, and pending
    reservations; they must fail or report discrepancies on incomplete data.
    """

    def reconcile(self, recovered: RecoveredInstance) -> tuple[str, ...]: ...


class StrategyRunnerStartup:
    """Build a read-only runner only after state recovery and reconciliation.

    This deliberately does NOT enable broker execution or reserve actions.
    """

    def __init__(
        self,
        journal: RecoveryJournal,
        broker: BrokerReconciler,
    ) -> None:
        self.journal = journal
        self.broker = broker

    def start(
        self,
        instance_id: str,
        *,
        strategy: Strategy,
        definition_hash: str,
        observations: Callable[[], Mapping[str, Any]] | None = None,
        evaluator: ConditionEvaluator | None = None,
        order_factory: Callable[[OrderInstruction, Journal], Order] | None = None,
        order_builder: OrderBuilder | None = None,
        event_journal: Journal | None = None,
        adopter: AdoptionService | None = None,
    ) -> StrategyRunner:
        """Explicitly activate a fresh instance, never resume an old one."""
        if event_journal is not self.journal or not event_journal.durable:
            raise StartupReconciliationError("Fresh activation requires the acquired durable journal")
        if (getattr(self.journal, "instance_id", None) != instance_id
                or getattr(self.journal, "definition_hash", None) != definition_hash):
            raise StartupReconciliationError("Activation identity differs from journal")
        strategy.validate_rules(check_style=False).raise_for_errors()
        if self.journal.recover(instance_id) is not None:
            raise StartupReconciliationError("Instance already exists; use explicit resume")
        initial = RecoveredInstance(instance_id, definition_hash, strategy.entry.key, 0)
        discrepancies = tuple(self.broker.reconcile(initial))
        if discrepancies:
            raise StartupReconciliationError("Broker preflight failed: " + "; ".join(discrepancies))
        self.journal.activate(strategy.entry.key, plan_id=strategy.id,
                              terminal_steps=tuple(key for key, step in strategy.steps.items() if step.is_terminal))
        runner = StrategyRunner(strategy, observations=observations, evaluator=evaluator,
                                order_factory=order_factory, order_builder=order_builder, journal=event_journal, adopter=adopter)
        runner.initialize_execution(instance_id=instance_id, definition_hash=definition_hash)
        return runner

    def resume(
        self,
        instance_id: str,
        *,
        strategy: Strategy,
        definition_hash: str,
        observations: Callable[[], Mapping[str, Any]] | None = None,
        evaluator: ConditionEvaluator | None = None,
        order_factory: Callable[[OrderInstruction, Journal], Order] | None = None,
        order_builder: OrderBuilder | None = None,
        event_journal: Journal | None = None,
        adopter: AdoptionService | None = None,
        restore_order: Callable[[ReservedOrder, Strategy, Any, Journal], Order] | None = None,
    ) -> StrategyRunner:
        """Recover an existing instance; never implicitly create one.

        The caller must pin the same canonical strategy definition hash used
        by the journal. A separate explicit activation API will handle new
        strategy instances when SQLite persistence is implemented.
        """
        recovered = self.journal.recover(instance_id)
        if recovered is None:
            raise StartupReconciliationError(
                f"Strategy instance {instance_id!r} is not recorded; "
                "cannot resume as a new instance"
            )
        if recovered.instance_id != instance_id:
            raise StartupReconciliationError("Journal returned the wrong instance")
        if recovered.definition_hash != definition_hash:
            raise StartupReconciliationError(
                "Strategy definition differs from pinned journal version"
            )
        if recovered.active_step_key not in strategy.steps:
            raise StartupReconciliationError(
                f"Unknown persisted active step: {recovered.active_step_key!r}"
            )
        if getattr(self.journal, "durable", False) is True and event_journal is not self.journal:
            raise StartupReconciliationError("Durable recovery requires the same acquired event journal")
        pending = recovered.pending_order
        active_rule = None
        action_index = None
        order = None
        if recovered.unresolved_invocations:
            if (pending is None or recovered.unresolved_invocations != (pending.invocation_id,)
                    or type(pending.order_id) is not int or pending.order_id <= 0):
                raise StartupReconciliationError("Unresolved reservation without a linked broker order; operator review required")
            if (recovered.incomplete_rule is None or restore_order is None
                    or event_journal is not self.journal or not event_journal.durable):
                raise StartupReconciliationError("Unresolved linked order lacks recoverable rule or runtime dependencies")
            import re
            from tradeplans.strategy.core import Trade
            step_key, rule_index = recovered.incomplete_rule
            if step_key != recovered.active_step_key or pending.step_key != step_key:
                raise StartupReconciliationError("Reserved order belongs to a different step")
            rules = strategy.steps[step_key].rules
            if not 0 <= rule_index < len(rules):
                raise StartupReconciliationError("Invalid active rule")
            active_rule = rules[rule_index]
            if recovered.incomplete_rule not in recovered.invoked_rules or recovered.incomplete_rule in recovered.rearmed_rules:
                raise StartupReconciliationError("Inconsistent active rule eligibility")
            prefix = f"{step_key}/rule[{rule_index}]/"
            match = re.fullmatch(r"action\[(\d+)\]", pending.action_path.removeprefix(prefix))
            if not pending.action_path.startswith(prefix) or match is None:
                raise StartupReconciliationError("Unrecognized reserved action path")
            action_index = int(match.group(1))
            if not 0 <= action_index < len(active_rule.actions):
                raise StartupReconciliationError("Invalid reserved action index")
            action = active_rule.actions[action_index]
            if not isinstance(action, Trade) or (action.verb, action.target) != (pending.action, pending.target):
                raise StartupReconciliationError("Reserved action differs from pinned rule")
            order = restore_order(pending, strategy, action, event_journal)
            if (not isinstance(order, Order) or order.journal is not event_journal
                    or order.source_action is not action or not order.is_restored):
                raise StartupReconciliationError("Invalid restored order")
        elif pending is not None:
            raise StartupReconciliationError("Unexpected pending reservation")
        elif recovered.incomplete_rule is not None:
            raise StartupReconciliationError("Incomplete rule invocation without unresolved order requires explicit recovery")
        discrepancies = tuple(self.broker.reconcile(recovered))
        if discrepancies:
            raise StartupReconciliationError(
                "Broker and journal disagree: " + "; ".join(discrepancies)
            )
        # Startup owns recovery interpretation; the runner gets explicit state.
        runner = StrategyRunner(
            strategy, observations=observations, evaluator=evaluator,
            order_factory=order_factory, order_builder=order_builder, journal=event_journal if event_journal is not None else StdoutJournal(), adopter=adopter,
            active_step_key=recovered.active_step_key,
        )
        runner.initialize_execution(
            instance_id=recovered.instance_id, definition_hash=recovered.definition_hash,
            invoked_rules=recovered.invoked_rules, rearmed_rules=recovered.rearmed_rules,
        )
        runner.active_rule = active_rule
        runner.active_action = active_rule.actions[action_index] if active_rule is not None else None
        runner.active_order = order
        return runner
