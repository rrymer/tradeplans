"""Strategy authoring and diagnostic execution commands."""
import argparse
import json
import sys
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from tradeplans.cli.errors import CommandError
from tradeplans.cli.tasks import Task, TaskGroup
from tradeplans.execution.runner import StrategyRunner
from tradeplans.strategy.scaffold import initialize_strategy
from tradeplans.strategy.utils import get_loader


def diagnostic_order(instruction):
    """Reject trading in diagnostic mode before any broker request."""
    action = instruction.action
    raise CommandError(
        f"Diagnostic run stopped at {action.verb} {action.target}; "
        "no order submitted and no step advanced. Use --submit for live execution."
    )


def run_task(args: argparse.Namespace, *, journal_stream=None) -> Task:
    if args.submit:
        raise CommandError("Live execution requires the durable run_live path")
    if (args.data is not None or args.data_file is not None) and not args.dry_run:
        raise CommandError("Synthetic data requires --dry-run")
    if args.dry_run:
        from tradeplans.execution.simulation import SimulatedRunner
        from tradeplans.execution.state import StdoutJournal, EventKind
        from tradeplans.execution.startup import RecoveredInstance
        from tradeplans.strategy.loader import YamlDocumentLoader
        source = Path(args.path).expanduser().read_bytes()
        if Path(args.path).suffix.lower() not in (".yaml", ".yml"):
            raise CommandError("Dry run requires a YAML strategy")
        resolver = None
        if args.data is None and args.data_file is None:
            from tradeplans.brokers.schwab.contracts import resolve_option
            from tradeplans.strategy.resolver import ContractResolver
            resolver = ContractResolver(resolve_option)
        plan = YamlDocumentLoader(resolver=resolver).load(source.decode("utf-8-sig"))
        journal = StdoutJournal(stream=journal_stream, pretty=(False if journal_stream is not None else
                                args.pretty if args.pretty is not None else sys.stdout.isatty()))
        identity = RecoveredInstance(str(uuid4()), sha256(source).hexdigest(), plan.entry.key, 0)
        runner = SimulatedRunner(plan, poll_seconds=args.interval, journal=journal, rule_recovery=identity)
        if args.data is not None or args.data_file is not None:
            from tradeplans.execution.playback import playback_task
            return playback_task(runner, inline=args.data, path=args.data_file, once=args.once)
        runner._record(EventKind.PLAN_VERSION_ACTIVATED, data={"simulated": True, "plan": plan.id})
        print("DRY RUN: immediate synthetic fills; starts flat, no live orders or database journal.", file=sys.stderr)
        def simulate_update():
            try:
                finished = runner.update()
            except RuntimeError as exc:
                raise CommandError(str(exc)) from exc
            if runner.suspended:
                raise CommandError(runner.suspend_reason)
            if finished or runner.get_step().is_terminal or args.once:
                runner._record(EventKind.PLAYBACK_FINISHED, data={
                    "simulated": True, "reason": "terminal" if runner.get_step().is_terminal else "once",
                    "terminal": runner.get_step().is_terminal,
                    "positions": dict(runner.simulated_positions),
                })
                return True
            return False
        return Task(simulate_update, args.interval)
    from tradeplans.brokers.schwab.contracts import resolve_option
    from tradeplans.strategy.resolver import ContractResolver
    plan = get_loader(args.path, resolver=ContractResolver(resolve_option)).load()
    from tradeplans.monitoring.strategy import schwab_snapshot
    from tradeplans.execution.state import StdoutJournal
    from tradeplans.strategy.core import Adopt
    journal = StdoutJournal(pretty=args.pretty if args.pretty is not None else True)
    instance_id = str(uuid4())
    definition_hash = sha256(Path(args.path).expanduser().read_bytes()).hexdigest()
    adopter = None
    if any(isinstance(action, Adopt) for step in plan.steps.values()
           for rule in step.rules for action in rule.actions):
        from tradeplans.brokers.schwab.api import account_numbers
        from tradeplans.execution.adoption import AccountAdopter
        try:
            adopter = AccountAdopter(plan, journal, account_numbers(),
                                     instance_id=instance_id, definition_hash=definition_hash)
        except RuntimeError as exc:
            raise CommandError(str(exc)) from exc
    runner = StrategyRunner(
        plan, poll_seconds=args.interval, order_executor=diagnostic_order,
        journal=journal, adopter=adopter,
        observations=(adopter.snapshot if adopter is not None else
                      lambda: schwab_snapshot(plan, simulated_positions={}, read_account_positions=True)),
        log_sink=lambda message: print(json.dumps({"mode": "diagnostic", "plan": plan.id,
            "action": "LOG", "message": message}), flush=True),
    )
    from tradeplans.execution.state import EventKind
    runner.initialize_execution(instance_id=instance_id, definition_hash=definition_hash)
    runner._record(EventKind.PLAN_VERSION_ACTIVATED, data={"diagnostic": True, "plan": plan.id})
    print(f"Diagnostic strategy run: {plan.id}; no live orders or durable activation. "
          "Account holdings are read-only; attributed strategy holdings start at zero.", flush=True)

    def update() -> bool:
        try:
            finished = runner.update()
        except RuntimeError as exc:
            raise CommandError(str(exc)) from exc
        if runner.suspended:
            raise CommandError(runner.suspend_reason)
        print(json.dumps({"mode": "diagnostic", "plan": plan.id,
                          "step": runner.active_step_key,
                          "finished": finished}), flush=True)
        return finished or args.once

    return Task(update, args.interval)


def run_group(args: argparse.Namespace, *, primary: Task | None = None) -> None:
    """Dashboard is a companion task, never an independent process lifetime."""
    if args.submit:
        raise CommandError("Live execution requires the durable run_live path")
    if getattr(args, "journal", None) is not None:
        if not args.dry_run or args.pretty is True:
            raise CommandError("--journal requires --dry-run and compact JSONL (not --pretty)")
        if primary is not None:
            raise CommandError("Journal destination must be opened before constructing the runner")
        from copy import copy
        destination = Path(args.journal).expanduser()
        # Exclusive creation prevents overwriting the plan, input data, or a prior run.
        with destination.open("x", encoding="utf-8") as stream:
            primary = run_task(args, journal_stream=stream)
            nested = copy(args)
            nested.journal = None
            if args.dashboard:
                from tradeplans.monitoring.simulation import journal_dashboard_task
                from contextlib import closing
                companion = journal_dashboard_task(destination, interval=args.dashboard_interval,
                                                   once=False, in_place=sys.stdout.isatty())
                if args.data is not None or args.data_file is not None:
                    # Unpaced playback still gets a final frame; refresh intermediate
                    # frames on monotonic time, not on every synthetic tick.
                    import time
                    due = float("-inf")
                    with closing(primary.update.__self__):
                        while True:
                            done = primary.update()
                            if done or time.monotonic() >= due:
                                companion.update()
                                due = time.monotonic() + companion.interval
                            if done:
                                break
                else:
                    TaskGroup([primary, companion], until=primary).run()
                    companion.update()
            else:
                run_group(nested, primary=primary)
        return
    if args.data is not None or args.data_file is not None:
        if not args.dry_run or args.dashboard:
            raise CommandError("Synthetic data requires --dry-run without --dashboard")
        from tradeplans.execution.playback import run_playback
        run_playback(primary if primary is not None else run_task(args))
        return
    if args.dashboard:
        if args.dry_run:
            raise CommandError("--dry-run emits JSON lines; use dashboard separately for actual account positions")
        from tradeplans.cli.commands.dashboard import companion_task
        companion = companion_task(interval=args.dashboard_interval, once=args.once)
        primary = primary if primary is not None else run_task(args)
        # Initial dashboard snapshot even for --once / terminal plans.
        TaskGroup([companion, primary], until=primary).run()
    else:
        TaskGroup([primary if primary is not None else run_task(args)]).run()


def run_live(args):
    """Run an explicitly authorized durable live strategy session."""
    if not args.submit:
        raise CommandError("Live execution requires --submit")
    from tradeplans.brokers.schwab.api import account_numbers
    from tradeplans.execution.adoption import AccountAdopter
    from tradeplans.execution.startup import StrategyRunnerStartup, StartupReconciliationError
    from tradeplans.store.instances import resolve_instance_id
    from tradeplans.store.journal import SQLiteJournal, JournalError
    from tradeplans.strategy.loader import YamlDocumentLoader
    from tradeplans.strategy.resolver import ContractResolver
    from tradeplans.brokers.schwab.contracts import resolve_option
    from tradeplans.brokers.schwab.order import SchwabOrder
    from tradeplans.brokers.schwab.transport import SchwabHTTPTransport
    from tradeplans.strategy.core import Trade, Close, Cancel, Repeat, OnFailure
    from tradeplans.execution.state import EventKind
    import signal

    if args.dashboard or args.journal or args.data is not None or args.data_file is not None or args.pretty is not None:
        raise CommandError("Durable mode does not support dashboard or synthetic journal options")
    source = Path(args.path).expanduser().read_bytes()
    plan = YamlDocumentLoader(resolver=ContractResolver(resolve_option)).load(source.decode("utf-8-sig"))
    # First live slice: only existing, explicitly attributed exposure.
    # Entry, repeat reservations and cancellation need separate review.
    for step in plan.steps.values():
        for rule in step.rules:
            for action in rule.actions:
                if isinstance(action, Close) and (rule.repeat is not Repeat.ONCE or action.on_failure is not OnFailure.SUSPEND):
                    raise CommandError("Live CLOSE requires ONCE and SUSPEND")
    digest = sha256(source).hexdigest()
    instance = resolve_instance_id(args.resume) if args.resume else str(uuid4())
    account = account_numbers()
    requested = False
    shutdown_summary = None
    try:
        with SQLiteJournal(instance, digest, account) as journal:
            service = AccountAdopter(plan, journal, account)
            if len(set(service.keys.values())) != len(service.keys):
                raise CommandError("Live position aliases must identify distinct instruments")
            startup = StrategyRunnerStartup(journal, service)
            method = startup.resume if args.resume else startup.start
            transport = SchwabHTTPTransport(account)

            def builder(instruction, event_journal, identity):
                # Recheck actual holdings and conflicting orders immediately
                # before construction; journal validates the owned close.
                service.check_orders()
                service.verify_claims(service.holdings())
                return SchwabOrder(instruction, journal=event_journal,
                                   context=identity, transport=transport, ownership=journal)

            if getattr(args, "force", False):
                if not args.resume:
                    raise CommandError("--force requires --resume and --submit")
                journal.force_resume(plan, definition_hash=digest, reconciler=service)
            runner = method(instance, strategy=plan, definition_hash=digest,
                            event_journal=journal, observations=service.snapshot,
                            adopter=service, order_builder=builder)
            print(f"LIVE: {instance}; broker writes enabled", flush=True)
            def update():
                done = runner.update()
                if runner.suspended:
                    raise CommandError(runner.suspend_reason)
                print(json.dumps({"instance_id": instance, "step": runner.active_step_key,
                                  "owned": {alias: journal.owned_legs(alias).get(key, 0)
                                            for alias, key in service.keys.items()}}), flush=True)
                return done or args.once or runner.get_step().is_terminal
            def request_shutdown(signum, frame):
                # No I/O, cancellation, exception or journal call from the
                # signal handler. Repeated signals remain cooperative.
                nonlocal requested
                requested = True

            def stopping():
                return requested

            runner.shutdown_requested = stopping
            previous = {}
            try:
                for signum in (signal.SIGINT, signal.SIGTERM):
                    previous[signum] = signal.signal(signum, request_shutdown)
                TaskGroup([Task(update, args.interval)], shutdown_requested=stopping).run()
                if requested:
                    # Read the authoritative persisted state only after the
                    # order/runner has returned from its critical section.
                    recovered = journal.recover(instance)
                    pending = recovered.pending_order
                    shutdown_summary = {
                        "instance_id": instance,
                        "step": runner.active_step_key,
                        "incomplete_rule": recovered.incomplete_rule,
                        "pending_order_id": pending.order_id if pending else None,
                        "unresolved_invocations": list(recovered.unresolved_invocations),
                    }
                    runner._record(EventKind.RUN_SHUTDOWN_REQUESTED, data=shutdown_summary)
                    runner._record(EventKind.RUN_SHUTDOWN_COMPLETED, data=shutdown_summary)
            finally:
                for signum, handler in previous.items():
                    signal.signal(signum, handler)
    except (JournalError, StartupReconciliationError, NotImplementedError, RuntimeError) as exc:
        raise CommandError(str(exc)) from exc
    if shutdown_summary is not None:
        print("Shutdown complete; journal committed and execution lock released. "
              "No orders canceled or positions liquidated.", flush=True)
        print(json.dumps(shutdown_summary), flush=True)
        if shutdown_summary["unresolved_invocations"] or shutdown_summary["incomplete_rule"] is not None:
            print("Resume requires reconciliation/operator review.", flush=True)
    return 0


def list_runs(args: argparse.Namespace) -> int:
    """Read persisted instance metadata without opening an execution session."""
    from tradeplans.store.instances import list_instances
    if (args.dry_run or args.submit or args.dashboard or args.once or args.journal
            or args.data is not None or args.data_file is not None or args.pretty is not None):
        raise CommandError("--list cannot be combined with execution or journal output options")
    if args.path and args.plan_path:
        raise CommandError("Specify only one plan filter")
    rows = list_instances(plan_path=args.plan_path or args.path)
    print(f'{"INSTANCE":<36} {"PLAN":<24} {"STEP":<20} {"STATUS":<14} LAST EVENT (UTC)')
    for row in rows:
        print(f'{row.short_id:<36} {row.plan_id or "-":<24} {row.step:<20} '
              f'{row.status:<14} {row.last_activity or "-"}')
    if not rows:
        print("No matching persisted strategy instances.")
    return 0


def reconcile(args: argparse.Namespace) -> int:
    """Explicitly resolve a linked terminal order using a broker GET only."""
    from tradeplans import conf
    from tradeplans.brokers.schwab.api import account_numbers
    from tradeplans.brokers.schwab.transport import SchwabHTTPTransport
    from tradeplans.store.instances import list_instances, resolve_instance_id
    from tradeplans.store.journal import SQLiteJournal, JournalError

    instance_id = resolve_instance_id(args.instance_id)
    summary = next(row for row in list_instances() if row.instance_id == instance_id)
    conf.ensure_config_file()
    account = account_numbers()
    try:
        with SQLiteJournal(instance_id, summary.definition_hash, account) as journal:
            event = journal.reconcile_order(SchwabHTTPTransport(account))
    except JournalError as exc:
        raise CommandError(str(exc)) from exc
    print(json.dumps({"instance_id": instance_id, "status": "Suspended",
                      "order_id": event.data["order_id"],
                      "order_status": event.data["status"],
                      "sequence": event.sequence}, indent=2))
    print("Order reconciled; no broker writes or strategy continuation. Explicit disposition required.")
    return 0


def abandon(args: argparse.Namespace) -> int:
    """Explicit operator action; no plan file or broker write required."""
    from tradeplans import conf
    from tradeplans.brokers.schwab.api import account_numbers
    from tradeplans.store.instances import list_instances, resolve_instance_id
    from tradeplans.store.journal import SQLiteJournal, JournalError

    instance_id = resolve_instance_id(args.instance_id)
    summary = next(row for row in list_instances() if row.instance_id == instance_id)
    conf.ensure_config_file()
    try:
        with SQLiteJournal(instance_id, summary.definition_hash, account_numbers()) as journal:
            event = journal.abandon(reason=args.reason)
    except JournalError as exc:
        raise CommandError(str(exc)) from exc
    print(json.dumps({"instance_id": instance_id, "status": "Abandoned",
                      "released_legs": event.data["released_legs"]}, indent=2))
    print("No broker orders canceled or positions liquidated.")
    return 0


def run(args: argparse.Namespace) -> int:
    if args.strategy_command == "init":
        target = initialize_strategy(args.path)
        print(f"Created strategy definition: {target}")
        print("Edit the example values before use. No strategy instance activated.")
        return 0
    if args.strategy_command == "abandon":
        return abandon(args)
    if args.strategy_command == "reconcile":
        return reconcile(args)
    if args.strategy_command == "run":
        if args.list_runs:
            return list_runs(args)
        if args.submit:
            return run_live(args)
        run_group(args)
        return 0
    raise CommandError("Unknown strategy command")
