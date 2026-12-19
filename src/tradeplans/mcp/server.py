"""Serve two credential-free tools over loopback HTTP."""
import secrets
from typing import Annotated

from mcp.server import MCPServer
from pydantic import Field

server = MCPServer("TradePlans demo")


@server.tool()
def hello(name: str) -> str:
    """Greet someone by name."""
    return f"Hello, {name}!"


@server.tool()
def generate_random_number(maximum: Annotated[int, Field(strict=True, ge=0)] = 100) -> int:
    """Draw a random integer from zero through maximum, inclusive."""
    return secrets.randbelow(maximum + 1)


if __name__ == "__main__":
    server.run(transport="streamable-http", host="127.0.0.1", port=8000)
