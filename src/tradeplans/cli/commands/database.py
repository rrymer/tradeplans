"""db command handlers."""
from __future__ import annotations

import argparse
from tradeplans import conf
from tradeplans.cli.errors import CommandError


def run(args: argparse.Namespace) -> int:
    if args.command == "db":
        import json
        from tradeplans.store import database

        if args.db_command == "init":
            version = database.initialize()
            print(f"Database ready: {database.default_db_path()} (schema {version})")
            from tradeplans.analytics.bootstrap import initialize_catalogs
            initialize_catalogs(populate=getattr(args, "catalogs", False),
                                offline=getattr(args, "offline", False))
        elif args.db_command == "status":
            print(json.dumps(database.status(), indent=2))
        elif args.db_command == "migrate":
            version = database.migrate()
            print(f"Database schema version: {version}")
        elif args.db_command == "schema":
            print(database.schema_sql(), end="")
        elif args.db_command == "tail":
            from tradeplans.store.journal_reader import tail_task
            from tradeplans.cli.tasks import TaskGroup
            TaskGroup([tail_task(args.instance_id, path=args.source, lines=args.lines,
                                 follow=args.follow, interval=args.interval)]).run()
        elif args.db_command == "backup":
            print(f"Backup created: {database.backup(args.destination, source=args.source)}")
        return 0
    raise CommandError("Unknown command")
