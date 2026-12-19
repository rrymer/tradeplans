"""One durable live strategy per process. The caller owns scheduling and signals."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from tradeplans.brokers.schwab.api import account_numbers
from tradeplans.brokers.schwab.contracts import resolve_option
from tradeplans.brokers.schwab.order import SchwabOrder
from tradeplans.brokers.schwab.transport import SchwabHTTPTransport
from tradeplans.execution.adoption import AccountAdopter
from tradeplans.execution.runner import StrategyRunner
from tradeplans.execution.startup import StrategyRunnerStartup
from tradeplans.execution.state import EventKind
from tradeplans.store.instances import resolve_instance_id
from tradeplans.store.journal import SQLiteJournal
from tradeplans.strategy.core import Close, OnFailure, Repeat, Strategy
from tradeplans.strategy.loader import YamlDocumentLoader
from tradeplans.strategy.resolver import ContractResolver


@dataclass
class LiveSession:
    journal: SQLiteJournal
    adopter: AccountAdopter
    runner: StrategyRunner

    def update(self) -> bool:
        """Advance one plan by one synchronous pass."""
        done = self.runner.update()
        if self.runner.suspended:
            raise RuntimeError(
                f"{self.journal.instance_id}: {self.runner.suspend_reason}"
            )
        return done or self.runner.get_step().is_terminal

    def status(self):
        return {
            "instance_id": self.journal.instance_id,
            "step": self.runner.active_step_key,
            "owned": self.adopter.owned_quantities(),
        }

    def record_shutdown(self):
        """Read persisted evidence only after the last critical section returns."""
        instance = self.journal.instance_id
        recovered = self.journal.recover(instance)
        pending = recovered.pending_order
        summary = {
            "instance_id": instance,
            "step": self.runner.active_step_key,
            "incomplete_rule": recovered.incomplete_rule,
            "pending_order_id": pending.order_id if pending else None,
            "unresolved_invocations": list(recovered.unresolved_invocations),
        }
        self.runner._record(EventKind.RUN_SHUTDOWN_REQUESTED, data=summary)
        self.runner._record(EventKind.RUN_SHUTDOWN_COMPLETED, data=summary)
        return summary


def _load(source: bytes) -> Strategy:
    plan = YamlDocumentLoader(resolver=ContractResolver(resolve_option)).load(
        source.decode("utf-8-sig")
    )
    for step in plan.steps.values():
        for rule in step.rules:
            for action in rule.actions:
                if isinstance(action, Close) and (
                    rule.repeat is not Repeat.ONCE
                    or action.on_failure is not OnFailure.SUSPEND
                ):
                    raise ValueError("Live CLOSE requires ONCE and SUSPEND")
    return plan


class _LiveOrder(SchwabOrder):
    """Serialize preflight through submission/link, never the fill polling loop."""

    def __init__(self, *args, service, **kwargs):
        super().__init__(*args, **kwargs)
        self.service = service

    def _submit_new(self, shutdown_requested):
        if shutdown_requested and shutdown_requested():
            return False
        with self.journal.account_guard(self.service.instrument_keys):
            if shutdown_requested and shutdown_requested():
                return False
            self.service.check_orders()
            self.service.verify_claims(self.service.holdings())
            if shutdown_requested and shutdown_requested():
                return False
            return super()._submit_new(shutdown_requested)


@contextmanager
def running_live(
    path: str | Path,
    *,
    submit: bool,
    resume: str | None = None,
    force: bool = False,
    new_instance_id: str | None = None,
    expected_hash: str | None = None,
    shutdown_requested: Callable[[], bool] = lambda: False,
):
    """Open one independent instance. Only an explicit resume reuses an ID."""
    if submit is not True:
        raise ValueError("Live execution requires --submit")
    if force and not resume:
        raise ValueError("--force requires --resume and --submit")
    source = Path(path).expanduser().read_bytes()
    digest = sha256(source).hexdigest()
    if expected_hash is not None and digest != expected_hash:
        raise ValueError("Installed strategy definition changed")
    if resume is not None and new_instance_id is not None:
        raise ValueError("Cannot resume with a new instance ID")
    instance = resolve_instance_id(resume) if resume is not None else (new_instance_id or str(uuid4()))
    plan = _load(source)
    account = account_numbers()
    with SQLiteJournal(instance, digest, account) as journal:
        service = AccountAdopter(plan, journal, account)
        with journal.active_instruments(service.instrument_keys):
            yield _start(
                plan,
                journal,
                account,
                service,
                resume=resume is not None,
                force=force,
                stopping=shutdown_requested,
            )


def _start(plan, journal, account, service, *, resume, force, stopping):
    startup = StrategyRunnerStartup(journal, service)
    transport = SchwabHTTPTransport(account)

    def builder(instruction, event_journal, identity):
        return _LiveOrder(
            instruction,
            journal=event_journal,
            context=identity,
            transport=transport,
            ownership=journal,
            service=service,
        )

    if force:
        journal.force_resume(
            plan, definition_hash=journal.definition_hash, reconciler=service
        )
    method = startup.resume if resume else startup.start
    runner = method(
        journal.instance_id,
        strategy=plan,
        definition_hash=journal.definition_hash,
        event_journal=journal,
        observations=service.snapshot,
        adopter=service,
        order_builder=builder,
    )
    runner.shutdown_requested = stopping
    return LiveSession(journal, service, runner)
