"""Strategy execution orchestration.

Architectural role
------------------
Execution-control layer: run one immutable Strategy through its steps,
rules and actions using a current observation context.

Pattern
-------
Orchestrator / state machine. Actions implement the Command pattern;
the runner invokes commands and interprets their outcomes.

Responsibilities
----------------
- Acquire observations and supply context to the expression evaluator.
- Resolve execution-time expressions before invoking actions.
- Own rule eligibility, invocation history and rearming under repeat policies.
- Select the first eligible true rule and invoke its actions in declared order.
- Interpret ActionOutcome, apply failure policy and own step progression,
  suspension and execution-state transitions.
- Record run-state transitions through the journal interface.

Non-responsibilities
--------------------
Expression semantics belong to ConditionEvaluator; rule eligibility is
runner state, not evaluator state. Action behavior belongs to action.py
and the action's act() implementation. Order construction and execution
belong to the order layer. Definition compilation, broker communication
and persistence implementations belong to their respective modules.

Dependencies
------------
Strategy definitions, evaluator and observation contracts, action outcome
contracts and the journal. The intended direction is runner -> action ->
order -> broker/journal. Subordinate operations receive explicit inputs
and return outcomes; they must not reference or mutate the runner.

Design principles
-----------------
SRP / cohesion: own execution control, including rule eligibility, rather
than the implementation of each operation.
OCP: extend the action set through act() and ActionOutcome, not through
new action-type branches in normal runner dispatch.
LSP / ISP: collaborators should satisfy their behavioral contracts and
expose only the operations required by their consumers.
DIP / low coupling: use abstract contracts and explicitly supplied
dependencies rather than selecting concrete implementations in actions.
Encapsulation: the runner owns changes to execution-control state.

Refactor status
---------------
The action invocation/outcome boundary and resolved arguments are wired.
Recovery retains a conservative final-ADVANCE guard. Simulation and
diagnostic execution use explicit non-live executors. Live order builders receive the pinned execution identity explicitly.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import logging
import math
from uuid import uuid4
from hashlib import sha256
from decimal import Decimal
from typing import Any

from tradeplans.strategy.contracts import ConditionEvaluator, Expression
from tradeplans.strategy.core import Action, ActionOutcome, RunOutcome, Advance, OnFailure, OrderOutcome, Repeat, Rule, Strategy, StrategyStep
from tradeplans.execution.order import Order, OrderInstruction
from tradeplans.execution.action import ActionArguments, AdoptionService, action_inputs
from tradeplans.execution.broker import ExecutionContext, OrderBuilder
from types import MappingProxyType
from tradeplans.strategy.evaluator import PlanConditionError, SnapshotConditionEvaluator
from tradeplans.monitoring.strategy import schwab_snapshot
from tradeplans.execution.state import EventKind, Journal, StdoutJournal, StrategyEvent, append_checked


_DEFAULT_JOURNAL = object()


class StrategyRunner:
    """Coordinate one synchronous, stateful strategy instance.

    Pattern
    -------
    Orchestrator / state machine; caller of action commands.

    State ownership
    ---------------
    Active step, rule and action; invocation and rearming history;
    current observation context; execution identity and suspension state.
    The active order pointer is retained for the existing recovery path.

    Collaborators
    -------------
    Strategy supplies immutable intent. ConditionEvaluator evaluates
    expressions, without deciding rule eligibility. The observation
    provider supplies signals. Action.act() supplies operation outcomes.
    Journal records execution-control events.

    Invariants
    ----------
    Select at most one rule per update and invoke actions in order.
    Consume rule eligibility before executing its first action.
    Do not invoke further actions after suspension. Persist rule and
    step transitions before applying their corresponding in-memory changes
    through the configured journal. Every runner has a journal; durable
    execution requires explicit startup identity.
    Do not blindly replay interrupted rules or unresolved orders.

    Extension contract
    ------------------
    Normal dispatch accepts ActionOutcome from Action.act() without
    branching on action type. Resolved arguments supply dependencies
    downstream without passing this runner.

    Current limitations
    -------------------
    Recovery-specific constraints remain; live execution is restricted by the CLI preflight. Simulation uses an explicit non-live executor.
    """
    def __init__(
        self,
        strategy: Strategy,
        *,
        observations: Callable[[], Mapping[str, Any]] | None = None,
        evaluator: ConditionEvaluator | None = None,
        active_step_key: str | None = None,
        order_factory: Callable[[OrderInstruction, Journal], Order] | None = None,
        order_builder: OrderBuilder | None = None,
        journal: Journal | object = _DEFAULT_JOURNAL,
        adopter: AdoptionService | None = None,
        order_executor: Callable[[OrderInstruction], OrderOutcome] | None = None,
        log_sink: Callable[[str], None] | None = None,
        poll_seconds: float = 5.0,
        rule_recovery=None,
        shutdown_requested: Callable[[], bool] | None = None,
    ) -> None:
        if not isinstance(strategy, Strategy):
            raise TypeError("strategy must be a Strategy")
        strategy.validate_rules(check_style=False).raise_for_errors()
        resolved_step = strategy.entry.key if active_step_key is None else active_step_key
        if resolved_step not in strategy.steps:
            raise ValueError(f"Unknown active step: {resolved_step}")
        self.strategy = strategy
        self.active_step_key = resolved_step
        self._observation_source = observations or (lambda: schwab_snapshot(self.strategy))
        self.evaluator = evaluator or SnapshotConditionEvaluator()
        if order_factory is not None and order_builder is not None:
            raise ValueError("Configure only one order construction dependency")
        self.order_factory = order_factory
        self.order_builder = order_builder
        if journal is _DEFAULT_JOURNAL:
            journal = StdoutJournal()
        if journal is None:
            raise ValueError("StrategyRunner requires a journal")
        self.journal = journal
        self.adopter = adopter
        if order_executor is not None and (order_factory is not None or order_builder is not None or journal.durable):
            raise ValueError("Non-live executor cannot share a durable order runtime")
        self.order_executor = order_executor
        self.log_sink = log_sink
        self.shutdown_requested = shutdown_requested
        if type(poll_seconds) not in (int, float) or not 0 < poll_seconds <= 3600:
            raise ValueError("poll_seconds must be between 0 and 3600")
        self.poll_seconds = float(poll_seconds)
        self.suspended = False
        self.suspend_reason: str | None = None
        # Diagnostic runners are transient; startup restores durable eligibility.
        self._invoked_rules: set[tuple[str, int]] = set()
        self._rearmed_rules: set[tuple[str, int]] = set()
        self._context: Mapping[str, Any] | None = None
        self.instance_id = None
        self.definition_hash = None
        self.active_rule: Rule | None = None
        self.active_action: Action | None = None
        self.active_order: Order | None = None
        # Compatibility for transient simulation constructors; startup uses explicit state.
        if rule_recovery is not None:
            if rule_recovery.active_step_key != resolved_step or rule_recovery.incomplete_rule is not None:
                raise ValueError("Cannot restore incomplete rule or mismatched step")
            self.initialize_execution(instance_id=rule_recovery.instance_id,
                                      definition_hash=rule_recovery.definition_hash,
                                      invoked_rules=rule_recovery.invoked_rules,
                                      rearmed_rules=rule_recovery.rearmed_rules)

    def initialize_execution(self, *, instance_id, definition_hash, invoked_rules=(), rearmed_rules=()):
        """Attach execution identity and validate restored eligibility state.

        Initialization is single-use. Recovered rule keys must exist in
        the pinned definition; rearmed rules must have been invoked and
        use ON_FALSE. Invalid recovery raises rather than guessing.
        """
        if self.instance_id is not None:
            raise ValueError("Execution identity already initialized")
        self.instance_id, self.definition_hash = instance_id, definition_hash
        self._invoked_rules.update(invoked_rules)
        self._rearmed_rules.update(rearmed_rules)
        for step_key, index in self._invoked_rules | self._rearmed_rules:
            if step_key not in self.strategy.steps or not 0 <= index < len(self.strategy.steps[step_key].rules):
                raise ValueError("Recovered rule is absent from pinned definition")
        if not self._rearmed_rules <= self._invoked_rules:
            raise ValueError("Recovered rearming lacks invocation")
        if any(self.strategy.steps[s].rules[i].repeat is not Repeat.ON_FALSE
               for s, i in self._rearmed_rules):
            raise ValueError("Recovered rearming conflicts with repeat policy")

    def _ensure_execution_identity(self):
        """Assign a transient identity only when no durable startup is required."""
        if self.instance_id is None:
            if self.journal.durable:
                raise RuntimeError("Durable execution requires initialized identity")
            # Programmatic definitions have no original document bytes.
            # CLI startup supplies the exact source hash instead.
            self.initialize_execution(instance_id=str(uuid4()),
                                      definition_hash=sha256(repr(self.strategy).encode()).hexdigest())

    def _record(self, kind, *, step_key=None, data=None, identity=None):
        """Append every run-state event through the configured journal."""
        self._ensure_execution_identity()
        self.emit_event(StrategyEvent(
            kind=kind, instance_id=self.instance_id,
            definition_hash=self.definition_hash,
            step_key=step_key or self.active_step_key, data=data or {},
            action_path=identity.action_path if identity is not None else None,
            invocation_id=identity.invocation_id if identity is not None else None,
        ))

    def _record_rule(self, kind, key, rule):
        """Record a rule transition using its pinned step and rule index."""
        self._record(kind, step_key=key[0],
                     data={"rule_index": key[1], "repeat": rule.repeat.value,
                           "rule_id": rule.id, "rule_name": rule.name})


    def emit_event(self, event: StrategyEvent) -> StrategyEvent:
        """Append a checked event through the configured journal interface.

        Persistence failures propagate; this method does not implement
        the storage backend.
        """
        return append_checked(self.journal, event)

    def update_stream(self) -> None:
        """Acquire a fresh observation mapping from the configured provider.

        The runner owns the snapshot, not signal acquisition or expression
        semantics. The default Monitor adapter is read-only and does not
        establish broker order or position ownership.
        """
        context = self._observation_source()
        if not isinstance(context, Mapping):
            raise TypeError("observation context must be a mapping")
        self._context = context

    def get_step(self) -> StrategyStep:
        """Return the active step, restored by startup or explicitly selected."""
        return self.strategy.steps[self.active_step_key]

    def evaluate_rules(self, step: StrategyStep) -> Rule | None:
        """Select the first eligible true rule in declared order.

        Delegate every condition expression to ConditionEvaluator; reject
        non-Boolean results. Eligibility is execution-control state owned
        by this runner, not part of expression evaluation.

        ONCE is consumed by invocation; ON_FALSE rearms after an observed
        false following invocation; ALWAYS remains eligible on true.
        Record rearming before updating its in-memory state. This method
        selects a rule but does not invoke it or consume its eligibility.
        """
        if self._context is None:
            raise RuntimeError("evaluate_rules requires an active update snapshot")
        first: Rule | None = None
        for index, rule in enumerate(step.rules):
            try:
                outcome = self.evaluator.evaluate(rule.condition, self._context)
            except PlanConditionError as exc:
                name = f" ({rule.name})" if rule.name else ""
                raise PlanConditionError(f"WHEN in {step.key}/rule[{index}]{name}: {exc}") from exc
            if type(outcome) is not bool:
                raise PlanConditionError(
                    f"WHEN in {step.key} rule[{index}] did not evaluate to a boolean"
                )
            key = (step.key, index)
            if not outcome:
                if (rule.repeat is Repeat.ON_FALSE and key in self._invoked_rules
                        and key not in self._rearmed_rules):
                    self._record_rule(EventKind.CONDITION_FALSE_OBSERVED, key, rule)
                    self._rearmed_rules.add(key)
                continue
            eligible = (
                rule.repeat is Repeat.ALWAYS
                or key not in self._invoked_rules
                or (rule.repeat is Repeat.ON_FALSE and key in self._rearmed_rules)
            )
            if first is None and eligible:
                first = rule
        return first

    def get_actions(self, rule: Rule) -> tuple[Action, ...]:
        """Return ordered action definitions."""
        return rule.actions

    def act(self, action: Action) -> ActionOutcome:
        """Invoke the action command and interpret its typed outcome.

        Apply advancement, unconditional suspension for unresolved effects,
        or the action's failure policy. Invalid results and ordinary
        exceptions suspend the run and propagate. Action implementations
        own operation behavior and must not control runner state.

        Resolve arguments immediately before invocation and pass only
        downstream dependencies. Recovered orders bypass resolution.
        """
        identity = None
        try:
            arguments = self.resolve_arguments(action)
            identity = arguments.identity
            outcome = action.act(arguments)
            if not isinstance(outcome, ActionOutcome):
                raise TypeError("Action.act must return an ActionOutcome")
            if outcome is OrderOutcome.SHUTDOWN:
                return outcome  # Intentional stop, not a failed or completed action.
            if outcome is RunOutcome.UNRESOLVED:
                self.suspend(f"{action.verb}: unresolved execution", identity=identity)
            elif outcome is RunOutcome.ADVANCE:
                self.advance_step(identity=identity)
            elif not outcome.succeeded:
                reason = f"{action.verb}: {outcome.value}"
                if action.on_failure is OnFailure.SUSPEND:
                    self.suspend(reason, identity=identity)
                else:
                    logging.getLogger(__name__).warning("Accepted action failure: %s", reason)
            return outcome
        except Exception as exc:
            if not self.suspended:
                self.suspend(f"{action.verb} failed: {exc}", identity=identity)
            raise

    def resolve_quantity(self, expression: int | Expression | None) -> int | None:
        """Evaluate an integral quantity in the current execution context."""
        if expression is None:
            return None
        value = self.evaluator.evaluate(expression, {**(self._context or {}), **self.strategy.parameter_context()}) if isinstance(expression, Expression) else expression
        if type(value) not in (int, float) or not 0 < value < 2**63 or int(value) != value:
            raise PlanConditionError("Resolved quantity must be a positive integral int64")
        return int(value)

    def resolve_price(self, expression: Expression | None) -> Decimal | None:
        """Evaluate a finite positive order price using the current snapshot."""
        if expression is None:
            return None
        value = self.evaluator.evaluate(expression, {**(self._context or {}), **self.strategy.parameter_context()})
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise PlanConditionError("Order price must be a finite positive number")
        return Decimal(str(value))

    def resolve_arguments(self, action: Action) -> ActionArguments:
        """Resolve declared inputs and supply explicit invocation dependencies.

        The action registry declares required expression inputs. The runner
        evaluates them; it does not construct instructions or execute orders.
        """
        values = {}
        if self.active_order is None:
            for name, expression in action_inputs(action).items():
                if name == "quantity":
                    values[name] = self.resolve_quantity(expression)
                elif name in ("limit_price", "stop_price"):
                    values[name] = self.resolve_price(expression)
                else:
                    raise ValueError(f"Unsupported resolved input: {name}")
        identity = None
        if self.instance_id is not None and self.active_rule is not None:
            step = self.get_step()
            ri = next(i for i, rule in enumerate(step.rules) if rule is self.active_rule)
            ai = next(i for i, item in enumerate(self.active_rule.actions) if item is action)
            identity = ExecutionContext(
                instance_id=self.instance_id, definition_hash=self.definition_hash,
                step_key=step.key, action_path=f"{step.key}/rule[{ri}]/action[{ai}]",
                invocation_id=str(uuid4()),
            )
        return ActionArguments(
            positions=self.strategy.positions, values=MappingProxyType(values),
            journal=self.journal, order_factory=self.order_factory, order_builder=self.order_builder,
            adopter=self.adopter, identity=identity, restored_order=self.active_order,
            poll_seconds=self.poll_seconds, order_executor=self.order_executor,
            log_sink=self.log_sink, shutdown_requested=self.shutdown_requested,
        )

    def suspend(self, reason: str, *, identity=None) -> None:
        """Block further updates and record the first suspension transition.

        Suspension is runner-owned execution state, not an action or order
        side effect. Set the in-memory guard before attempting persistence
        so a failed journal append cannot leave the run enabled.
        """
        already_suspended = self.suspended
        self.suspended = True
        self.suspend_reason = reason
        if not already_suspended:
            self._record(EventKind.RUN_SUSPENDED, data={"reason": reason}, identity=identity)
        logging.getLogger(__name__).error("Strategy %s suspended: %s", self.strategy.id, reason)

    def advance_step(self, *, identity=None) -> None:
        """Apply the active step's declared destination to run state.

        Validate the destination and record STEP_ADVANCED before updating
        the in-memory pointer. With a durable journal this commits the
        transition first; transient runs may have no persistent record.
        """
        step = self.get_step()
        destination = step.destination
        if destination is None:
            raise ValueError(f"Step {step.key!r} has no destination")
        if destination not in self.strategy.steps:
            raise ValueError(f"Unknown destination step: {destination!r}")
        self._record(EventKind.STEP_ADVANCED, data={"destination": destination}, identity=identity)
        self.active_step_key = destination

    def stopping(self) -> bool:
        """Read the cooperative stop request without changing execution state."""
        return self.shutdown_requested is not None and self.shutdown_requested()

    def update(self, context: Mapping[str, Any] | None = None) -> bool:
        """Coordinate one sequential execution pass.

        Refresh observations, select the first eligible true rule, record
        invocation, and invoke its actions in order until done or suspended.
        A restored active order takes the recovery path instead of ordinary
        rule evaluation. Clear the transient snapshot on exit.

        Return True when entering the pass at a terminal step; advancement
        to a terminal step is observed on the next update. An explicit
        context overrides the observation provider for deterministic tests.
        Suspended runs reject updates; interrupted durable updates fail
        closed and propagate the exception.
        """
        if self.suspended:
            raise RuntimeError(f"Strategy suspended: {self.suspend_reason}")
        self._ensure_execution_identity()
        if self.stopping():
            return True
        step = self.get_step()
        if self.active_order is not None:
            return self._update_recovered_order()
        if step.is_terminal:
            return True
        self._context = None
        try:
            if context is None:
                self.update_stream()
            else:
                if not isinstance(context, Mapping):
                    raise TypeError("observation context must be a mapping")
                self._context = context

            self._context = {**self._context, **self.strategy.parameter_context()}
            rule = self.evaluate_rules(step)
            if self.stopping():
                return True
            if rule is not None:
                # Consume the whole rule before the first action; an interrupted
                # sequence must not be replayed blindly on the next update.
                rule_key = (step.key, next(
                    i for i, candidate in enumerate(step.rules) if candidate is rule
                ))
                self._record_rule(EventKind.RULE_INVOKED, rule_key, rule)
                self._invoked_rules.add(rule_key)
                self._rearmed_rules.discard(rule_key)
                self.active_rule = rule
                actions = self.get_actions(rule)
                for action in actions:
                    if self.stopping():
                        return True
                    self.active_action = action
                    outcome = self.act(action)
                    if outcome is OrderOutcome.SHUTDOWN:
                        return True
                    if self.suspended:
                        break
                if not self.suspended:
                    self._record_rule(EventKind.RULE_COMPLETED, rule_key, rule)
                    self.active_rule = self.active_action = None
        except BaseException:
            # Any failed commit or interrupted sequence must not permit another
            # update in this process. Recovery independently checks the journal.
            if self.instance_id is not None and not self.suspended:
                self.suspended = True
                self.suspend_reason = "Interrupted durable update; recovery required"
            raise
        finally:
            self._context = None
        # An ADVANCE to a terminal step is observed on the next update().
        return self.stopping()

    def _update_recovered_order(self) -> bool:
        """Coordinate recovery of an existing linked order commitment.

        Invoke the pinned action without reevaluating its original rule.
        Require consistent restored pointers. Only a final ADVANCE may
        follow reconciliation; other remaining actions require review.
        This guard is deliberately conservative and remains action-specific
        until the recovery contract is refactored. The restored order is
        passed to the action without resolving a new instruction.
        """
        rule, action, order = self.active_rule, self.active_action, self.active_order
        if rule is None or action is None or order is None or not order.is_restored:
            self.suspend("Inconsistent recovered order pointers")
            raise RuntimeError(self.suspend_reason)
        step = self.get_step()
        key = (step.key, next(i for i, item in enumerate(step.rules) if item is rule))
        index = next(i for i, item in enumerate(rule.actions) if item is action)
        try:
            # act applies the pinned action's failure policy.
            outcome = self.act(action)
            if outcome is OrderOutcome.SHUTDOWN:
                return True
            if self.suspended:
                return False
            self.active_order = None
            remaining = rule.actions[index + 1:]
            # Only a final ADVANCE is safe; no additional trade or log replay.
            if remaining and not (len(remaining) == 1 and isinstance(remaining[0], Advance)):
                self.suspend("Recovered order resolved; remaining rule actions require operator review")
                return False
            if remaining:
                # The only allowed continuation is local ADVANCE; finish it
                # to close the recovered rule without any new broker effect.
                self.active_action = remaining[0]
                self.act(remaining[0])
                if self.suspended:
                    return False
            self._record_rule(EventKind.RULE_COMPLETED, key, rule)
            self.active_order = self.active_action = self.active_rule = None
            return False
        except BaseException:
            self.suspended = True
            raise
