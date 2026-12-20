"""In-memory MCP tests. No server port, native service, credentials or orders."""
from importlib.util import find_spec
import unittest
from unittest.mock import patch


@unittest.skipUnless(find_spec("mcp"), "install the mcp extra to run MCP tests")
class MCPServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_discovery_and_install(self):
        from mcp import Client
        from tradeplans.mcp.server import server
        from tradeplans import services

        async with Client(server) as client:
            tools = await client.list_tools()
            self.assertEqual({tool.name for tool in tools.tools}, {
                "list_strategies", "list_instances", "get_strategy", "get_instance",
                "install_strategy", "start_strategy", "stop_strategy", "resume_strategy",
                "remove_strategy", "service_status"})
            with patch.object(services, "install_strategy", return_value=services.Result("OK")) as install:
                reply = await client.call_tool("install_strategy", {"strategy_yaml": "strategy: {}"})
                self.assertEqual(reply.structured_content["code"], "OK")
                install.assert_called_once_with(strategy_yaml="strategy: {}")

    async def test_live_gate_and_required_id(self):
        from mcp import Client
        from tradeplans.mcp.server import server
        from tradeplans import services

        async with Client(server) as client:
            for tool, key in (("start_strategy", "strategy_id"), ("resume_strategy", "instance_id")):
                with patch.object(services, tool, return_value=services.Result("OK")) as method:
                    for args in ({}, {key: "abc", "submit": "yes"}, {key: "abc", "submit": 1}):
                        self.assertTrue((await client.call_tool(tool, args)).is_error)
                    reply = await client.call_tool(tool, {key: "abc", "submit": True})
                    self.assertEqual(reply.structured_content["code"], "PERMISSION_DENIED")
                    method.assert_not_called()
                    reply = await client.call_tool(tool, {key: "abc"})
                    if tool == "start_strategy":
                        self.assertEqual(reply.structured_content["code"], "INVALID_STATE")
                        method.assert_not_called()
                        with patch("tradeplans.mcp.server._allow_live", True):
                            await client.call_tool(tool, {key: "abc", "submit": True})
                        method.assert_called_once_with("abc", True, passive=False)
                    else:
                        method.assert_called_once_with("abc", False)

    async def test_passive_observation_requires_no_live_gate_and_excludes_submit(self):
        from mcp import Client
        from tradeplans.mcp.server import server
        from tradeplans import services

        async with Client(server) as client:
            with patch.object(services, "start_strategy", return_value=services.Result("OK")) as start:
                args = {"strategy_id": "abc", "passive": True}
                result = await client.call_tool("start_strategy", args)
                self.assertEqual(result.structured_content["code"], "OK")
                conflict = await client.call_tool("start_strategy", dict(args, submit=True))
                self.assertEqual(conflict.structured_content["code"], "INVALID_STATE")
                invalid = await client.call_tool("start_strategy", dict(args, passive="yes"))
                self.assertTrue(invalid.is_error)
                start.assert_called_once_with("abc", False, passive=True)
