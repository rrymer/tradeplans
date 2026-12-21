"""Wait for the local MCP handshake, then supervise the OpenAI tunnel client."""
import asyncio
import os
import socket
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


def wait_for_mcp(port, stop):
    deadline = time.monotonic() + 10
    while not stop.is_set():
        try:
            if asyncio.run(mcp_ready(port)):
                return True
        except Exception:
            pass  # transient readiness failure, never run a strategy or broker call
        if time.monotonic() >= deadline:
            raise TimeoutError("MCP protocol readiness timed out")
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
