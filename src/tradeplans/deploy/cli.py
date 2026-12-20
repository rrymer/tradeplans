"""Standalone local management CLI for the Windows GitHub runner service."""

import argparse
import json
import sys


def build_parser():
    parser = argparse.ArgumentParser(prog="tradeplans-deploy", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    provision = commands.add_parser("provision", help="Register the configured GitHub runner")
    provision.add_argument("--account", required=True, help="Dedicated non-admin Windows runner account")
    provision.add_argument("--operator", help="Separate service manager account (defaults to current user)")
    provision.add_argument("--manual-start", action="store_true", help="Disable automatic startup at Windows boot")
    for verb, description in (
        ("status", "Show Windows runner service state"), ("start", "Start run.cmd"),
        ("stop", "Stop the runner (only when GitHub reports it idle)"),
        ("restart", "Restart the idle runner"), ("deprovision", "Delete the stopped runner service"),
    ):
        commands.add_parser(verb, help=description)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        print(f"{parser.prog}: runner service administration requires Windows", file=sys.stderr)
        return 1
    from tradeplans.deploy import windows
    try:
        result = windows.manage(
            args.command, account=getattr(args, "account", None),
            operator=getattr(args, "operator", None), manual_start=getattr(args, "manual_start", False),
        )
    except windows.pywintypes.error as exc:
        print(f"{parser.prog}: {exc.funcname} failed ({exc.winerror}): {exc.strerror}", file=sys.stderr)
        return 1
    except (ValueError, OSError) as exc:
        print(f"{parser.prog}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
