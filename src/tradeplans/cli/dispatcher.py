"""Dispatch CLI commands to their handlers."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from .tasks import TaskGroup
from collections.abc import Sequence
from tradeplans import conf
from .errors import CommandError
from .parser import build_parser
from .commands import init
from .commands import funds
from .commands import watchlist
from .commands import timeseries
from .commands import database
from .commands import auth
from .commands import positions
from .commands import monitor
from .commands import analytics
from .commands import options
from .commands import strategy
from .commands import dashboard

_HANDLERS = {
    "init": init.run,
    "funds": funds.run,
    "watchlist": watchlist.run,
    "timeseries": timeseries.run,
    "watchlists": watchlist.run,
    "db": database.run,
    "auth": auth.run,
    "positions": positions.run,
    "monitor": monitor.run,
    "analytics": analytics.run,
    "options": options.run,
    "strategy": strategy.run,
    "dashboard": dashboard.run,
}


def dispatch(args: argparse.Namespace) -> int:
    handler = _HANDLERS.get(args.command)
    if handler is None:
        raise CommandError("Unknown command")
    return handler(args)


def build_task(args: argparse.Namespace):
    """Convert supported monitoring commands to finite cooperative tasks."""
    if args.command == "db" and args.db_command == "tail":
        from tradeplans.store.journal_reader import tail_task
        return tail_task(args.instance_id, path=args.source, lines=args.lines,
                         follow=args.follow, interval=args.interval)
    if args.command == "dashboard":
        return dashboard.build_task(args)
    if args.command == "strategy" and args.strategy_command == "run":
        return strategy.run_task(args)
    if args.command == "monitor" and args.monitor_command == "plan":
        return monitor.plan_task(args)
    if args.command == "monitor" and args.monitor_command == "alert":
        from tradeplans.monitoring.alerts import alert_task
        return alert_task(symbol=args.symbol, position_id=args.position_id,
                          metric=args.metric, above=args.above, below=args.below,
                          interval=args.interval, once=args.once, exit_on_trigger=True,
                          stdout=args.stdout, notify=args.notify, gmail_notify=args.gmail_notify)
    if args.command == "positions" and args.positions_command == "monitor":
        from tradeplans.monitoring.positions import position_task
        return position_task(position_id=args.position_id, interval=args.interval,
                             once=args.once, include_ids=args.include_ids,
                             in_place=args.in_place, show_technicals=args.technicals)
    return None


def _is_task(args):
    return (args.command in ("monitor", "dashboard")
            or (args.command == "db" and args.db_command == "tail")
            or (args.command == "positions" and args.positions_command == "monitor")
            or (args.command == "strategy" and args.strategy_command == "run"))


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    from tradeplans.brokers.schwab.api import SchwabAPIError
    from tradeplans.brokers.schwab.auth import AuthError
    from tradeplans.integrations.provider import EmailDeliveryError
    from tradeplans.store.database import DatabaseError
    from sqlite3 import Error as SQLiteError
    try:
        if args.command == "strategy" and args.strategy_command == "run":
            if (args.also or args.also_resume) and (not args.submit or args.list_runs or args.force):
                raise CommandError("Additional plans require --submit without --list or --force")
            if args.path is not None and args.plan_path is not None:
                if Path(args.path).expanduser().resolve() != Path(args.plan_path).expanduser().resolve():
                    raise CommandError("Conflicting strategy YAML paths")
            if args.force and (not args.resume or not args.submit or args.list_runs):
                raise CommandError("--force requires --resume and --submit")
            if args.list_runs:
                args.plan_path = args.plan_path or args.path
                return strategy.list_runs(args)
            if args.resume is not None and not args.submit:
                raise CommandError("Durable resume requires --submit")
            args.path = args.path or args.plan_path
            if args.path is None:
                raise CommandError("Strategy YAML path required")
        if args.command == "strategy" and args.strategy_command == "run" and args.submit:
            if not args.path or not Path(args.path).expanduser().is_file():
                raise CommandError("Strategy YAML file required")
            if args.dashboard or args.journal or args.data is not None or args.data_file is not None or args.pretty is not None:
                raise CommandError("--submit does not support dashboard or synthetic journal options")
        if args.command == "strategy" and args.strategy_command == "run" and args.dry_run and args.dashboard and not args.journal:
            raise CommandError("--dry-run --dashboard requires --journal PATH")
        offline = (args.command == "strategy" and args.strategy_command == "run"
                   and (args.data is not None or args.data_file is not None))
        if offline and not args.dry_run:
            raise CommandError("Synthetic data requires --dry-run")
        if args.command == "strategy" and args.strategy_command == "run" and args.journal is not None:
            if not args.dry_run or args.pretty is True:
                raise CommandError("--journal requires --dry-run and compact JSONL (not --pretty)")
        offline = offline or (args.command == "dashboard" and args.journal is not None)
        if not offline and (args.command not in ("init", "strategy") or _is_task(args)):
            conf.ensure_config_file()
        if args.command == "strategy" and args.strategy_command == "run":
            if args.submit:
                return strategy.run_live(args)
            strategy.run_group(args, primary=None if args.journal is not None else build_task(args))
            return 0
        if _is_task(args):
            TaskGroup([build_task(args)]).run()
            return 0
        return dispatch(args)
    except KeyboardInterrupt:
        if _is_task(args):
            print("\nMonitoring stopped.", file=sys.stderr if (args.command == "db" or getattr(args, "dry_run", False)) else sys.stdout)
            return 0
        raise
    except (CommandError, ValueError, OSError, SchwabAPIError, AuthError, EmailDeliveryError, DatabaseError, SQLiteError) as exc:
        print(f"{parser.prog}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
