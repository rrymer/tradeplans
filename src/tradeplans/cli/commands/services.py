"""Administrative entry point. No MCP tools delegate to this module."""
from dataclasses import asdict
import json

from tradeplans import services
from tradeplans.services import pool
from ..errors import CommandError


def run(args):
    if args.service_command == "status":
        result = services.service_status()
        print(json.dumps(asdict(result), indent=2))
        return int(result.code != "OK")
    if not pool.enabled():
        raise CommandError("Service pool administration requires Windows")
    from tradeplans.services import windows
    try:
        windows.administer(args.service_command, getattr(args, "count", None),
                           args.account, getattr(args, "operator", None))
    except windows.pywintypes.error as exc:
        raise CommandError(f"{exc.funcname} failed ({exc.winerror}): {exc.strerror}") from exc
    return 0
