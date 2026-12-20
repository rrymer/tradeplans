"""Local Windows-only MCP listener administration; never exposed as an MCP tool."""

from importlib.util import find_spec
import json
import sys

from ..errors import CommandError


def run(args):
    if sys.platform != "win32":
        raise CommandError("MCP service administration requires Windows")
    if args.mcp_command == "provision" and find_spec("mcp") is None:
        raise CommandError("Install TradePlans with the mcp extra before provisioning the MCP service")
    from tradeplans.mcp import windows
    try:
        result = windows.manage(
            args.mcp_command, account=getattr(args, "account", None),
            operator=getattr(args, "operator", None), port=getattr(args, "port", 8000),
            allow_live=getattr(args, "allow_live", False),
            manual_start=getattr(args, "manual_start", False),
        )
    except windows.pywintypes.error as exc:
        raise CommandError(f"{exc.funcname} failed ({exc.winerror}): {exc.strerror}") from exc
    print(json.dumps(result, indent=2))
    return 0
