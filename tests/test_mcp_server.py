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
                "remove_strategy", "service_status", "journal_status", "tail_journal",
                "abandon_strategy", "reconcile_strategy", "account_funds", "position_dashboard"})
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


@unittest.skipUnless(find_spec("mcp"), "install the mcp extra to run MCP tests")
class JournalToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from mcp import Client
        from tradeplans import conf
        from tradeplans.mcp.server import server
        from tradeplans.store.journal import SQLiteJournal

        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(conf, "DB_PATH", str(Path(directory) / "test.sqlite3")))
        self.enterContext(patch.object(conf, "ISOLATED_ENVIRONMENT", True))
        self.account = self.enterContext(patch("tradeplans.brokers.schwab.api.account_numbers",
                                              return_value="test-account"))
        self.transport = self.enterContext(patch("tradeplans.brokers.schwab.transport.SchwabHTTPTransport"))
        self.broker = self.transport.return_value
        self.broker._account_hash = "test-account"
        self.journal = SQLiteJournal("instance-123", "digest", "test-account")
        with self.journal as journal:
            journal.activate("entry", plan_id="example")
        self.connection = Client(server)

    async def invoke(self, name, code="OK", **kwargs):
        response = await self.client.call_tool(name, kwargs)
        self.assertFalse(response.is_error, response)
        self.assertEqual(response.structured_content["code"], code, response)
        return response.structured_content["records"]

    def reserve(self):
        from tradeplans.execution.state import StrategyEvent, EventKind
        fields = dict(instance_id="instance-123", definition_hash="digest", step_key="entry",
                      action_path="0.0", invocation_id="buy")
        payload = {"orderLegCollection": [{"instruction": "BUY", "quantity": 1,
                                          "instrument": {"assetType": "EQUITY", "symbol": "SPY"}}]}
        with self.journal as journal:
            journal.reserve_order(StrategyEvent(kind=EventKind.ACTION_RESERVED, **fields,
                data=dict(action="BUY", target="shares", payload=payload, order_id=None)))
            journal.append(StrategyEvent(kind=EventKind.ORDER_LINKED, **fields, data={"order_id": 42}))
        self.broker.get_order.return_value = {
            "orderId": 42, "status": "FILLED", "filledQuantity": 1,
            "orderLegCollection": [dict(payload["orderLegCollection"][0], legId=1)],
            "orderActivityCollection": [{"activityType": "EXECUTION",
                                         "executionLegs": [{"legId": 1, "quantity": 1}]}]}

    async def test_read_while_locked_and_page_without_broker(self):
        async with self.connection as self.client:
            self.reserve()
            args = {"instance_id": "instance-123"}
            with self.journal:
                status, = await self.invoke("journal_status", **args)
                self.assertEqual(status["unresolved_invocations"][0]["order_id"], 42)
                events = await self.invoke("tail_journal", **args, lines=2)
                self.assertEqual([e["sequence"] for e in events], [2, 3])
                self.assertNotIn("payload", events[0]["data"])
                page = await self.invoke("tail_journal", **args, after=1, lines=1)
                self.assertEqual(page, events[:1])
                first, = await self.invoke("tail_journal", after=0, lines=1)
                second, = await self.invoke("tail_journal", after=first["journal_cursor"], lines=1)
                self.assertEqual(second["sequence"], 2)
                self.assertEqual(await self.invoke("tail_journal", **args, after=3), [])
            self.account.assert_not_called()
            self.transport.assert_not_called()

    async def test_exact_ids_and_bounds(self):
        async with self.connection as self.client:
            for name in ("tail_journal", "journal_status", "abandon_strategy", "reconcile_strategy"):
                await self.invoke(name, "NOT_FOUND", instance_id="instance")
            for args in ({"lines": 0}, {"lines": 101}, {"after": -1}, {"lines": True}):
                self.assertTrue((await self.client.call_tool("tail_journal", args)).is_error)
            await self.invoke("abandon_strategy", "INVALID_ARGUMENT", instance_id="instance-123", reason=" ")
            self.account.assert_not_called()

    async def test_reconcile_and_release_local_claims_only(self):
        async with self.connection as self.client:
            self.reserve()
            args = {"instance_id": "instance-123"}
            await self.invoke("abandon_strategy", "INVALID_STATE", **args)
            with self.journal:
                await self.invoke("reconcile_strategy", "INVALID_STATE", **args)
            self.broker.get_order.assert_not_called()
            result, = await self.invoke("reconcile_strategy", **args)
            self.assertEqual(result["order_status"], "FILLED")
            self.assertEqual(result["status"], "Suspended")
            status, = await self.invoke("journal_status", **args)
            self.assertEqual(status["owned_legs"][0]["quantity"], 1)
            self.assertFalse(status["unresolved_invocations"])
            released, = await self.invoke("abandon_strategy", **args, reason="Test cleanup")
            self.assertEqual(released["released_legs"], status["owned_legs"])
            status, = await self.invoke("journal_status", **args)
            self.assertTrue(status["abandoned"])
            self.assertFalse(status["owned_legs"])
            events = await self.invoke("tail_journal", **args)
            self.assertEqual(events[-1]["data"]["reason"], "Test cleanup")
            self.assertFalse(any("snapshot" in e["data"] for e in events))
            await self.invoke("abandon_strategy", "INVALID_STATE", **args)
            self.broker.get_order.assert_called_once_with(42)
            self.broker.place_order.assert_not_called()
            self.broker.cancel_order.assert_not_called()

    async def test_nonterminal_order_and_wrong_account_leave_journal_intact(self):
        async with self.connection as self.client:
            self.reserve()
            args = {"instance_id": "instance-123"}
            before = await self.invoke("tail_journal", **args)
            self.broker.get_order.return_value = {"orderId": 42, "status": "WORKING"}
            await self.invoke("reconcile_strategy", "INVALID_STATE", **args)
            self.account.return_value = "other-account"
            await self.invoke("abandon_strategy", "INVALID_STATE", **args)
            self.assertEqual(await self.invoke("tail_journal", **args), before)


@unittest.skipUnless(find_spec("mcp"), "install the mcp extra to run MCP tests")
class DashboardToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from tradeplans.monitoring import positions
        self.stock = {"instrument": {"assetType": "EQUITY", "symbol": "SPY"},
                      "longQuantity": 2, "shortQuantity": 0, "averagePrice": 480,
                      "marketValue": 1000, "currentDayProfitLoss": -2.5}
        self.account = {"securitiesAccount": {
            "accountNumber": "private-number", "positions": [self.stock],
            "currentBalances": {"cashBalance": 0, "buyingPower": 5000, "extra": "private-field"}}}
        self.fetch = self.enterContext(patch.object(positions, "get_positions", return_value=[self.account]))
        self.quotes = self.enterContext(patch("tradeplans.brokers.schwab.quotes.get_quotes",
                                              return_value={"SPY": {"quote": {"lastPrice": 500}}}))
        self.metrics = self.enterContext(patch.object(positions, "technicals_for_positions"))
        self.enterContext(patch.object(positions.PositionStore, "reconcile", side_effect=AssertionError))

    async def test_refresh_and_funds(self):
        from datetime import datetime, timezone
        from mcp import Client
        from tradeplans.mcp.server import server
        async with Client(server) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            for name in ("account_funds", "position_dashboard"):
                self.assertTrue(tools[name].annotations.read_only_hint)
            reply = await client.call_tool("position_dashboard", {})
            self.assertNotIn("private-", str(reply))
            snapshot, = reply.structured_content["records"]
            self.assertEqual(datetime.fromisoformat(snapshot["fetched_at"]).tzinfo, timezone.utc)
            self.assertEqual(snapshot["funds"]["cashBalance"], 0)
            self.assertIsNone(snapshot["funds"]["optionBuyingPower"])
            stock, = snapshot["positions"]
            self.assertEqual(stock["price"], 500)
            self.assertEqual(stock["day_pnl"], -2.5)
            self.assertEqual(stock["unrealized_pnl"], 40)
            self.assertNotIn("technicals", stock)
            self.account["securitiesAccount"]["currentBalances"]["cashBalance"] = 300
            funds = await client.call_tool("account_funds", {})
            self.assertEqual(funds.structured_content["records"][0]["funds"]["cashBalance"], 300)
            self.quotes.assert_called_once()
            self.account["securitiesAccount"]["positions"] = []
            empty = await client.call_tool("position_dashboard", {})
            self.assertEqual(empty.structured_content["records"][0]["positions"], [])
            self.assertEqual(self.fetch.call_count, 3)
            self.metrics.assert_not_called()

    async def test_option_filter_keeps_structure_and_underlying(self):
        from mcp import Client
        from tradeplans.mcp.server import server
        put = "SPY   270115P00490000"
        leg = {"instrument": {"symbol": put, "assetType": "OPTION"},
               "longQuantity": 0, "shortQuantity": 1, "marketValue": -100, "averagePrice": 2}
        hedge = {"instrument": {"symbol": "SPY   270115P00480000", "assetType": "OPTION"},
                 "longQuantity": 1, "shortQuantity": 0}
        self.account["securitiesAccount"]["positions"].extend([leg, hedge])
        self.quotes.return_value = {put: {"quote": {"mark": 1, "lastPrice": 2, "underlyingPrice": 500}}}
        self.metrics.return_value = {"OPTION:" + put: {"rsi_5m": 42}}
        async with Client(server) as client:
            reply = await client.call_tool("position_dashboard", {"symbol": put.lower(), "technicals": True})
            record, = reply.structured_content["records"]
            position, = record["positions"]
            self.assertEqual(position["code"], "BV")
            self.assertEqual(position["price"], 1)
            self.assertEqual(position["underlying_price"], 500)
            self.assertEqual(position["unrealized_pnl"], 100)
            self.assertEqual(position["technicals"]["rsi_5m"], 42)
            self.assertEqual(record["funds"]["buyingPower"], 5000)
            self.metrics.assert_called_once_with([leg])
            self.quotes.assert_called_once_with([put])

    async def test_missing_quotes_and_sanitized_errors(self):
        from mcp import Client
        from tradeplans.brokers.schwab.api import SchwabAPIError
        from tradeplans.mcp.server import server
        async with Client(server) as client:
            invalid = await client.call_tool("position_dashboard", {"symbol": " "})
            self.assertEqual(invalid.structured_content["code"], "INVALID_ARGUMENT")
            self.assertTrue((await client.call_tool("position_dashboard", {"technicals": "yes"})).is_error)
            self.fetch.assert_not_called()
            self.quotes.side_effect = SchwabAPIError("private-error")
            reply = await client.call_tool("position_dashboard", {})
            snapshot, = reply.structured_content["records"]
            self.assertIn("warning", snapshot)
            self.assertIsNone(snapshot["positions"][0]["price"])
            self.assertNotIn("private-", str(reply))
            self.fetch.return_value = [self.account, self.account]
            result = await client.call_tool("position_dashboard", {})
            self.assertEqual(result.structured_content["code"], "INVALID_STATE")
            self.fetch.side_effect = SchwabAPIError("private-account")
            failed = await client.call_tool("account_funds", {})
            self.assertEqual(failed.structured_content["code"], "BROKER_ERROR")
            self.assertNotIn("private-", str(failed))
