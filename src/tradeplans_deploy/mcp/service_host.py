"""Windows SCM host for the environment's loopback MCP HTTP listener."""

import asyncio
import sys
from threading import Event



async def serve_http(port, allow_live, stop, ready):
    """Report running only after the socket is listening; drain on SCM stop."""
    import uvicorn
    from tradeplans_deploy.mcp import server

    server._allow_live = allow_live
    app = server.server.streamable_http_app(host="127.0.0.1")
    http = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, log_config=None, access_log=False,
        timeout_graceful_shutdown=30,
    ))

    async def watch():
        announced = False
        while not stop.is_set():
            if http.started and not announced:
                ready()
                announced = True
            await asyncio.sleep(0.1)
        http.should_exit = True

    async with asyncio.TaskGroup() as tasks:
        watcher = tasks.create_task(watch())
        try:
            await http.serve()
        except SystemExit as exc:
            # Uvicorn uses SystemExit for a bind failure. SCM must see failure.
            raise RuntimeError("MCP HTTP startup failed") from exc
        finally:
            watcher.cancel()
    if not http.started and not stop.is_set():
        raise RuntimeError("MCP HTTP server did not start")


def main():
    if sys.platform != "win32":
        raise RuntimeError("MCP service hosting requires Windows")
    # The SCM bootstrap has selected the environment before package imports.
    from tradeplans_deploy.mcp import service_config
    from tradeplans.services import native

    name, payload = sys.argv[1:]
    owner, settings, port, allow_live = service_config.decode(payload)
    stop = Event()

    def run(ready):
        if native.identity() != owner or name != service_config.service_name():
            raise PermissionError("MCP service identity or environment differs from provisioning")
        if settings != service_config.settings_for_mcp():
            raise ValueError("MCP service settings differ from provisioning")
        asyncio.run(serve_http(port, allow_live, stop, ready))

    from tradeplans.windows_service import host
    host(name, run, stop, ready_after_start=True)


if __name__ == "__main__":
    main()
