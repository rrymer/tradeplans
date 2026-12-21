"""Pinned local MCP trust files. Never fall back to HTTP or ambient CAs."""
from pathlib import Path
import ssl
import sys

ROOT = Path(r"C:\ProgramData\TradePlans-MCP-TLS") if sys.platform == "win32" else Path.home() / ".tradeplans-mcp-tls"


def server_options():
    return dict(ssl_certfile=str(ROOT / "server.crt"), ssl_keyfile=str(ROOT / "server.key"),
                ssl_ca_certs=str(ROOT / "ca.crt"), ssl_cert_reqs=ssl.CERT_REQUIRED)


def client_context():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=str(ROOT / "ca.crt"))
    context.load_cert_chain(ROOT / "client.crt", ROOT / "client.key")
    return context


def client_args():
    return ["--mcp.client-cert", str(ROOT / "client.crt"),
            "--mcp.client-key", str(ROOT / "client.key"),
            "--ca-bundle", str(ROOT / "ca.crt")]
