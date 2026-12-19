"""Account-scoped live sessions. Independent workers share one durable writer lease."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from math import isfinite
from pathlib import Path
from threading import Event, Lock
from time import monotonic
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


@dataclass(frozen=True)
class LivePlan:
    path: str | Path
    resume: str | None = None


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

    def __init__(self, *args, gate, service, stop, **kwargs):
        super().__init__(*args, **kwargs)
        self.gate = gate
        self.service = service
        self.stop = stop

    def _submit_new(self, shutdown_requested):
        with self.gate:
            if shutdown_requested():
                return False
            try:
                self.service.check_orders()
                self.service.verify_claims(self.service.holdings())
                if shutdown_requested():
                    return False
                return super()._submit_new(shutdown_requested)
            except BaseException:
                self.stop.set()
                raise


def _start(plan, journal, account, service, *, resume, force, group):
    startup = StrategyRunnerStartup(journal, service)
    transport = SchwabHTTPTransport(account)

    def builder(instruction, event_journal, identity):
        return _LiveOrder(
            instruction,
            journal=event_journal,
            context=identity,
            transport=transport,
            ownership=journal,
            gate=group.gate,
            service=service,
            stop=group.stop,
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
    runner.shutdown_requested = group.stopping
    return LiveSession(journal, service, runner)


class LiveGroup:
    """Nonblocking handle. Workers never install process signal handlers."""

    def __init__(self, shutdown_requested):
        self.shutdown_requested = shutdown_requested
        self.stop = Event()
        self._ready = Event()
        self.gate = Lock()
        self.futures = {}
        self.summaries = []

    def request_stop(self):
        """Signal all workers without waiting for pending broker I/O."""
        self.stop.set()

    def stopping(self):
        return self.stop.is_set() or self.shutdown_requested()

    def wait(self):
        # Keep the main thread responsive to SIGINT on Windows.
        pending = set(self.futures.values())
        while pending:
            _, pending = wait(pending, timeout=0.1)
        for future in self.futures.values():
            future.result()

    def _drive(self, session, interval, once, report):
        try:
            self._ready.wait()
            while not self.stopping():
                done = session.update()
                report(session.status())
                if done or once:
                    return
                # Delay from completion, without catch-up bursts.
                due = monotonic() + interval
                while not self.stopping() and (remaining := due - monotonic()) > 0:
                    self.stop.wait(min(remaining, 0.1))
        except BaseException:
            self.stop.set()
            raise


@contextmanager
def running_live(
    requests: Iterable[LivePlan],
    *,
    submit: bool,
    interval: float = 5,
    once: bool = False,
    force: bool = False,
    shutdown_requested: Callable[[], bool] = lambda: False,
    on_ready: Callable[[str, LivePlan], None] = lambda instance, spec: None,
    report: Callable[[dict], None] = lambda status: None,
):
    """Prepare all plans before starting workers. Context exit stops and joins them."""
    group = LiveGroup(shutdown_requested)
    if not isfinite(interval) or interval <= 0:
        raise ValueError("Task interval must be positive and finite")
    if submit is not True:
        raise ValueError("Live execution requires --submit")
    batch = tuple(requests)
    if not batch:
        raise ValueError("At least one plan required")
    if force and (len(batch) != 1 or not batch[0].resume):
        raise ValueError("--force requires a single --resume and --submit")
    sources = [Path(spec.path).expanduser().read_bytes() for spec in batch]
    digests = [sha256(source).hexdigest() for source in sources]
    if len(set(digests)) != len(batch):
        raise ValueError("Duplicate plan content in live group")
    ids = [
        resolve_instance_id(spec.resume) if spec.resume is not None else str(uuid4())
        for spec in batch
    ]
    if len(set(ids)) != len(batch):
        raise ValueError("Duplicate live instance")
    plans = [_load(source) for source in sources]
    account = account_numbers()
    with SQLiteJournal.group(zip(ids, digests, strict=True), account) as journals:
        services = [
            AccountAdopter(plan, journal, account)
            for plan, journal in zip(plans, journals, strict=True)
        ]
        seen = set()
        for service in services:
            if seen.intersection(service.instrument_keys):
                raise ValueError("Concurrent plans must use disjoint instruments")
            seen.update(service.instrument_keys)
        sessions = []
        for spec, plan, journal, service in zip(
            batch, plans, journals, services, strict=True
        ):
            if group.stopping():
                break
            sessions.append(
                _start(
                    plan,
                    journal,
                    account,
                    service,
                    resume=spec.resume is not None,
                    force=force,
                    group=group,
                )
            )
        with ThreadPoolExecutor(
            max_workers=len(batch), thread_name_prefix="live"
        ) as pool:
            try:
                for session in sessions:
                    group.futures[session.journal.instance_id] = pool.submit(
                        group._drive, session, interval, once, report
                    )
                for session, spec in zip(sessions, batch, strict=False):
                    on_ready(session.journal.instance_id, spec)
                group._ready.set()
                yield group
            finally:
                interrupted = group.stopping() or any(
                    not f.done() for f in group.futures.values()
                )
                group.stop.set()
                group._ready.set()
                wait(group.futures.values())
                if interrupted:
                    group.summaries = [
                        session.record_shutdown() for session in sessions
                    ]
        group.wait()
