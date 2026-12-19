"""Exercise the optional MCP integration without ports or credentials."""
from importlib.util import find_spec
import unittest
from unittest.mock import patch


@unittest.skipUnless(find_spec("mcp"), "install the mcp extra to run MCP tests")
class MCPServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_discovery_and_greeting(self):
        from mcp import Client
        from tradeplans.mcp.server import server

        async with Client(server) as client:
            tools = await client.list_tools()
            self.assertEqual({tool.name for tool in tools.tools}, {"hello", "generate_random_number"})
            result = await client.call_tool("hello", {"name": "Ada"})
            self.assertEqual(result.structured_content, {"result": "Hello, Ada!"})

    async def test_inclusive_range_and_invalid_maximum(self):
        from mcp import Client
        from tradeplans.mcp.server import server

        async with Client(server) as client:
            with patch("tradeplans.mcp.server.secrets.randbelow", return_value=100) as draw:
                result = await client.call_tool("generate_random_number", {})
                draw.assert_called_once_with(101)
                self.assertEqual(result.structured_content, {"result": 100})
            zero = await client.call_tool("generate_random_number", {"maximum": 0})
            self.assertEqual(zero.structured_content, {"result": 0})
            for value in (-1, True, 1.5):
                with self.subTest(value=value):
                    reply = await client.call_tool("generate_random_number", {"maximum": value})
                    self.assertTrue(reply.is_error)
