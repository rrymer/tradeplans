"""Local management of TradePlans remote access and deployment infrastructure."""
import argparse
from importlib import import_module
from importlib.util import find_spec
import json
import sys


def build_parser():
    parser = argparse.ArgumentParser(prog="tradeplans-deploy", description=__doc__)
    components = parser.add_subparsers(dest="component", required=True)
    for component in ("mcp", "tunnel", "runner", "integrator"):
        group = components.add_parser(component)
        commands = group.add_subparsers(dest="command", required=True)
        provision = commands.add_parser("provision", help="Register Windows service")
        provision.add_argument("--account", required=True, help="Existing Windows service runtime account")
        provision.add_argument("--operator", help="Windows service management account")
        provision.add_argument("--manual-start", action="store_true", help="Disable automatic boot startup")
        if component == "mcp":
            provision.add_argument("--port", type=int, default=8000)
            provision.add_argument("--allow-live", action="store_true")
            serve = commands.add_parser("serve", help="Run the MCP listener in the foreground")
            serve.add_argument("--port", type=int, default=8000)
            serve.add_argument("--allow-live", action="store_true")
        elif component == "tunnel":
            provision.add_argument("--executable", help="Absolute tunnel-client.exe path (or TRADEPLANS_TUNNEL_EXE)")
            provision.add_argument("--profile-file", required=True, help="Absolute initialized tunnel YAML profile")
            provision.add_argument("--log-level", choices=("debug", "info", "warn"), default="info")
            check = commands.add_parser("check-mcp", help="Check local mTLS and MCP discovery as the current user")
            check.add_argument("--port", type=int, default=8000)
        for verb in ("status", "start", "stop", "restart", "deprovision"):
            commands.add_parser(verb)
    manifest = components.add_parser("release-manifest", help="Print canonical paths from a trusted wheel")
    manifest.add_argument("wheel")
    release = components.add_parser("release", help="Local candidate preparation")
    from tradeplans_deploy.activation import add_parser
    add_parser(release.add_subparsers(dest="command", required=True))
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.component == "release-manifest":
        from tradeplans_deploy.integrator.wheel import generate
        print(json.dumps(generate(args.wheel), indent=2))
        return 0
    if args.component == "release":
        from tradeplans_deploy.activation import cli
        return cli(args)
    if args.component == "tunnel" and args.command == "check-mcp":
        from tradeplans_deploy.mcp.service_config import validate_port
        from tradeplans_deploy.tunnel.service_host import check_mcp
        try:
            port = validate_port(args.port)
        except ValueError as exc:
            parser.error(str(exc))
        result = check_mcp(port)
        print(json.dumps(result, indent=2))
        return 0 if result["ready"] else 1
    if args.component == "mcp" and args.command == "serve":
        if find_spec("mcp") is None:
            print("Install TradePlans with the mcp extra", file=sys.stderr)
            return 1
        from tradeplans_deploy.mcp import service_config
        try:
            port = service_config.validate_port(args.port)
        except ValueError as exc:
            parser.error(str(exc))
        from tradeplans_deploy.mcp.service_host import listener
        listener(port, args.allow_live).run()
        return 0
    if sys.platform != "win32":
        print(f"{parser.prog}: service administration requires Windows", file=sys.stderr)
        return 1
    if args.component in ("mcp", "tunnel") and args.command == "provision" and find_spec("mcp") is None:
        print("Install TradePlans with the mcp extra", file=sys.stderr)
        return 1
    windows = import_module(f"tradeplans_deploy.{args.component}.windows")
    options = dict(account=getattr(args, "account", None),
                   operator=getattr(args, "operator", None),
                   manual_start=getattr(args, "manual_start", False))
    if args.component == "mcp":
        options.update(port=getattr(args, "port", 8000), allow_live=getattr(args, "allow_live", False))
    elif args.component == "tunnel":
        options.update(executable=getattr(args, "executable", None), profile_file=getattr(args, "profile_file", None),
                       log_level=getattr(args, "log_level", "info"))
    try:
        if args.component == "mcp" and args.command == "provision":
            from tradeplans import conf
            conf.ensure_config_file()
        result = windows.manage(args.command, **options)
    except windows.pywintypes.error as exc:
        print(f"{parser.prog}: {exc.funcname} failed ({exc.winerror}): {exc.strerror}", file=sys.stderr)
        return 1
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"{parser.prog}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
