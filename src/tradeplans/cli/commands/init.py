"""init command handlers."""
from __future__ import annotations

import argparse
from tradeplans import conf
from tradeplans.cli.errors import CommandError


def run(args: argparse.Namespace) -> int:
    if args.command == "init":
        if destination := getattr(args, "infrastructure", None):
            if args.catalogs or args.offline:
                raise CommandError("Infrastructure export cannot initialize catalogs")
            from tradeplans_deploy.mcp.service_config import export_settings
            export_settings(destination)
            return 0
        created = conf.ensure_config_file()
        action = "Created" if created else "Already exists (unchanged)"
        print(f"{action}: {conf.CONFIG_PATH}")
        from tradeplans.store import database

        version = database.initialize()
        print(f"Database ready: {database.default_db_path()} (schema {version})")
        from tradeplans.analytics.bootstrap import initialize_catalogs
        initialize_catalogs(populate=getattr(args, "catalogs", False),
                            offline=getattr(args, "offline", False))
        return 0
    raise CommandError("Unknown command")
