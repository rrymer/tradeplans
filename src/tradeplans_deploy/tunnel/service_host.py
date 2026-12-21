"""Wait for the local MCP handshake, then supervise the OpenAI tunnel client."""
import asyncio
import os
import socket
import ssl
import sys
from threading import Event
import time
from urllib.request import build_opener, ProxyHandler, HTTPRedirectHandler

from tradeplans_deploy import loopback_tls
from tradeplans_deploy.process import run_process
from tradeplans_deploy.tunnel import config


async def mcp_ready(port):
    import httpx2
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    # A successful initialize and discovery of this application's read-only
    # service_status tool proves protocol readiness without executing tools.
    async with asyncio.timeout(4):
        async with httpx2.AsyncClient(verify=loopback_tls.client_context(), trust_env=False, timeout=3) as client:
            async with streamable_http_client(f"https://127.0.0.1:{port}/mcp", http_client=client) as streams:
                async with ClientSession(*streams) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    return any(tool.name == "service_status" for tool in tools.tools)


def readiness_failure(exc):
    """Classify nested failures without exposing exception messages or credentials."""
    pending, seen = [exc], set()
    categories = set()
    while pending and len(seen) < 64:
        error = pending.pop()
        if id(error) in seen:
            continue
        seen.add(id(error))
        if isinstance(error, ImportError):
            categories.add("DEPENDENCY_IMPORT_FAILED")
        elif isinstance(error, PermissionError):
            categories.add("ACCESS_DENIED")
        elif isinstance(error, FileNotFoundError):
            categories.add("FILE_NOT_FOUND")
        elif isinstance(error, ssl.SSLError):
            categories.add("TLS_FAILED")
        elif isinstance(error, TimeoutError):
            categories.add("TIMEOUT")
        elif isinstance(error, ConnectionError):
            categories.add("CONNECTION_FAILED")
        if isinstance(error, BaseExceptionGroup):
            pending.extend(error.exceptions[:64])
        if error.__cause__ is not None:
            pending.append(error.__cause__)
        elif error.__context__ is not None and not error.__suppress_context__:
            pending.append(error.__context__)
    for category in ("DEPENDENCY_IMPORT_FAILED", "ACCESS_DENIED", "FILE_NOT_FOUND",
                     "TLS_FAILED", "CONNECTION_FAILED", "TIMEOUT"):
        if category in categories:
            return category
    return "MCP_HANDSHAKE_FAILED"


def check_mcp(port):
    """One local authenticated discovery attempt, without executing any MCP tool."""
    try:
        ready = asyncio.run(mcp_ready(port))
    except Exception as exc:
        return {"ready": False, "detail": readiness_failure(exc)}
    return {"ready": ready, "detail": "READY" if ready else "SERVICE_STATUS_NOT_FOUND"}


def wait_for_mcp(port, stop):
    deadline = time.monotonic() + 10
    while not stop.is_set():
        result = check_mcp(port)
        if result["ready"]:
            return True
        if time.monotonic() >= deadline:
            raise TimeoutError("MCP protocol readiness timed out: " + result["detail"])
        stop.wait(0.25)
    return False


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def tunnel_ready(port):
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        with opener.open(f"http://127.0.0.1:{port}/readyz", timeout=1) as response:
            return response.status == 200
    except OSError:
        return False


def run_tunnel(exe, profile, mcp_port, health_port, level, stop, ready, *, check_key):
    exe = config.executable_path(str(exe))
    profile, actual_health, key_path = config.validate_profile(profile, mcp_port)
    check_key(key_path)
    check_key(loopback_tls.ROOT / "client.key")
    if health_port != actual_health:
        raise ValueError("Tunnel health port differs from provisioning")
    if not wait_for_mcp(mcp_port, stop):
        return
    # Do not accidentally report readiness from another tunnel already running.
    with socket.socket() as check:
        if sys.platform == "win32":
            check.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        check.bind(("127.0.0.1", health_port))
    # Ignore ambient tunnel-client overrides from the interactive or SCM
    # environment. The service uses the pinned profile and its local file key.
    keep = {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA",
            "APPDATA", "PATH", "COMSPEC", "PROGRAMDATA", "SYSTEMDRIVE"}
    environment = {k: v for k, v in os.environ.items() if k.upper() in keep}
    run_process(exe, config.arguments(profile, health_port, level), exe.parent,
                stop, ready, probe=lambda: tunnel_ready(health_port), environment=environment)


def main():
    if sys.platform != "win32":
        raise RuntimeError("OpenAI tunnel service hosting requires Windows")
    from tradeplans import windows_service

    owner, dependency, port, exe, profile, health, level = config.decode(sys.argv[1])
    stop = Event()

    def run(ready):
        windows_service.verify_runtime(owner, restricted=True)
        run_tunnel(exe, profile, port, health, level, stop, ready,
                   check_key=lambda path: windows_service.verify_key_acl(path, owner))

    windows_service.host(config.service_name(dependency), run, stop, ready_after_start=True)


if __name__ == "__main__":
    main()
