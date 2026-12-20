"""Credential-free Windows MCP service contract and HTTP lifecycle tests."""

import asyncio
from contextlib import redirect_stdout
from importlib.util import find_spec
from io import StringIO
import base64
import json
from pathlib import Path
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import MagicMock, patch

from tradeplans import conf
from tradeplans_deploy.cli import main, build_parser
from tradeplans_deploy.mcp import service_config
from tradeplans.services import native, pool


class ServiceConfigTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(conf, "DB_PATH", str(root / "db.sqlite3")))
        self.enterContext(patch.object(conf, "ENV_DIR", root))
        self.enterContext(patch.object(conf, "CONFIG_PATH", root / "config.yaml"))

    def test_name_is_per_database_not_a_worker_slot(self):
        original = service_config.service_name()
        self.assertTrue(original.startswith("tradeplans-mcp-"))
        self.assertFalse(pool.owns(original))
        with patch.object(conf, "DB_PATH", str(Path(conf.DB_PATH).with_name("other.db"))):
            self.assertNotEqual(service_config.service_name(), original)

    def test_payload_pins_only_selected_environment_and_live_setting(self):
        with patch.dict("os.environ", {"UNRELATED_SECRET": "never-copy"}):
            payload = service_config.encode("S-1-5-21-100", 8766, True)
        owner, settings, port, live = service_config.decode(payload)
        self.assertEqual((owner, port, live), ("S-1-5-21-100", 8766, True))
        self.assertEqual(settings, native.service_settings())
        self.assertNotIn("UNRELATED_SECRET", settings)
        self.assertIn(str(conf.CONFIG_PATH), settings.values())
        self.assertIn(str(Path(conf.DB_PATH).resolve()), settings.values())
        image = service_config.image(service_config.service_name(), payload)
        self.assertIn("tradeplans_deploy.mcp.service_host", image)
        self.assertIn("-I -S", image)
        self.assertTrue(image.endswith(payload))
        self.assertNotIn("never-copy", image)

    def test_invalid_port_or_payload(self):
        for port in (0, 65536, True):
            with self.subTest(port=port):
                with self.assertRaises(ValueError):
                    service_config.encode("sid", port, False)
        settings = {**native.service_settings(), "UNRELATED_SECRET": "never-copy"}
        bad = base64.urlsafe_b64encode(json.dumps(["sid", settings, 8000, False]).encode()).decode()
        with self.assertRaises(ValueError):
            service_config.decode(bad)

    def test_cli_routes_operations_and_defaults_to_passive(self):
        parser = build_parser()
        args = parser.parse_args(["mcp", "provision", "--account", "Operator"])
        self.assertEqual(args.port, 8000)
        self.assertFalse(args.allow_live)
        self.assertFalse(args.manual_start)
        args = parser.parse_args(["mcp", "provision", "--account", "Operator",
                                  "--allow-live", "--port", "8766", "--manual-start"])
        self.assertEqual((args.port, args.allow_live, args.manual_start), (8766, True, True))
        for verb in ("status", "start", "stop", "restart", "deprovision"):
            self.assertEqual(parser.parse_args(["mcp", verb]).command, verb)
        from tradeplans_deploy import cli
        fake = MagicMock()
        fake.manage.return_value = {"state": "RUNNING"}
        with (patch.object(cli.sys, "platform", "win32"),
              patch.dict(sys.modules, {"tradeplans_deploy.mcp.windows": fake}),
              patch.object(conf, "ensure_config_file") as ensure,
              redirect_stdout(StringIO()) as output):
            self.assertEqual(main(["mcp", "status"]), 0)
            self.assertEqual(json.loads(output.getvalue()), {"state": "RUNNING"})
            ensure.assert_not_called()
        fake.manage.assert_called_once_with("status", account=None, operator=None,
                                            port=8000, allow_live=False, manual_start=False)


@unittest.skipUnless(find_spec("mcp"), "install the mcp extra to run MCP tests")
class ServiceHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def test_ready_after_listener_and_cooperative_stop(self):
        from tradeplans_deploy.mcp import server, service_host
        stop = Event()
        fake = MagicMock()
        fake.started = False
        fake.should_exit = False

        async def serve():
            fake.started = True
            while not fake.should_exit:
                await asyncio.sleep(0.01)

        fake.serve = serve

        def ready():
            self.assertTrue(fake.started)
            self.assertTrue(server._allow_live)
            stop.set()

        callback = MagicMock(side_effect=ready)
        with (patch("uvicorn.Server", return_value=fake),
              patch("uvicorn.Config") as config,
              patch.object(server.server, "streamable_http_app") as app,
              patch.object(server, "_allow_live", False)):
            await asyncio.wait_for(service_host.serve_http(8766, True, stop, callback), 3)
        callback.assert_called_once()
        app.assert_called_once_with(host="127.0.0.1")
        self.assertEqual(config.call_args.kwargs["host"], "127.0.0.1")
        self.assertEqual(config.call_args.kwargs["port"], 8766)
        self.assertTrue(fake.should_exit)

    async def test_startup_failure_never_reports_ready(self):
        from tradeplans_deploy.mcp import server, service_host
        fake = MagicMock()
        fake.started = False

        async def serve():
            raise SystemExit(1)

        fake.serve = serve
        callback = MagicMock()
        with (patch("uvicorn.Server", return_value=fake),
              patch("uvicorn.Config"),
              patch.object(server.server, "streamable_http_app"),
              patch.object(server, "_allow_live", False)):
            with self.assertRaises(ExceptionGroup):
                await service_host.serve_http(8766, False, Event(), callback)
        callback.assert_not_called()


@unittest.skipUnless(sys.platform == "win32", "Windows SCM adapter")
class WindowsMCPTests(unittest.TestCase):
    def setUp(self):
        from tradeplans_deploy.mcp import windows
        from tradeplans import windows_service
        self.w = windows
        self.host = windows_service
        self.name = service_config.service_name()
        self.scm = windows_service.scm

    def state(self, state, pid=0, code=0):
        return {"CurrentState": state, "ProcessId": pid, "Win32ExitCode": code,
                "ServiceSpecificExitCode": 0}

    def test_status_missing_and_start_stop_wait(self):
        w, scm = self.w, self.scm
        with (patch.object(scm, "OpenSCManager"), patch.object(scm, "OpenService") as open_service,
              patch.object(scm, "CloseServiceHandle"), patch.object(scm, "QueryServiceStatusEx") as read,
              patch.object(scm, "StartService") as start, patch.object(scm, "ControlService") as stop,
              patch.object(self.host.time, "sleep")):
            open_service.side_effect = self.host.pywintypes.error(1060, "OpenService", "absent")
            self.assertEqual(w.manage("status")["state"], "NOT_INSTALLED")
            open_service.side_effect = None
            read.side_effect = [self.state(scm.SERVICE_STOPPED),
                                self.state(scm.SERVICE_START_PENDING), self.state(scm.SERVICE_RUNNING, 123)]
            self.assertEqual(w.manage("start")["pid"], 123)
            start.assert_called_once_with(open_service.return_value, [])
            self.assertEqual(open_service.call_args.args[2], scm.SERVICE_QUERY_STATUS | scm.SERVICE_START)
            read.side_effect = [self.state(scm.SERVICE_RUNNING, 123),
                                self.state(scm.SERVICE_STOP_PENDING, 123), self.state(scm.SERVICE_STOPPED)]
            self.assertEqual(w.manage("stop")["state"], "STOPPED")
            stop.assert_called_once_with(open_service.return_value, scm.SERVICE_CONTROL_STOP)

    def test_restart_waits_for_stop_before_start_and_fails_on_startup_error(self):
        w, scm = self.w, self.scm
        with (patch.object(scm, "OpenSCManager"), patch.object(scm, "OpenService"),
              patch.object(scm, "CloseServiceHandle"), patch.object(scm, "QueryServiceStatusEx") as read,
              patch.object(scm, "StartService") as start, patch.object(scm, "ControlService") as stop,
              patch.object(self.host.time, "sleep")):
            read.side_effect = [
                self.state(scm.SERVICE_RUNNING, 123),
                self.state(scm.SERVICE_STOP_PENDING, 123), self.state(scm.SERVICE_STOPPED),
                self.state(scm.SERVICE_STOPPED), self.state(scm.SERVICE_START_PENDING),
                self.state(scm.SERVICE_RUNNING, 456),
            ]
            self.assertEqual(w.manage("restart")["pid"], 456)
            stop.assert_called_once()
            start.assert_called_once()
            read.side_effect = [self.state(scm.SERVICE_STOPPED),
                                self.state(scm.SERVICE_STOPPED, code=1064)]
            with self.assertRaisesRegex(ValueError, "1064"):
                w.manage("start")

    def test_provision_uses_dedicated_account_and_narrow_grant(self):
        w, scm = self.w, self.scm
        sid, user = self.host._account(None)
        with (patch.object(self.host, "_require_admin"), patch.object(self.host, "_account", return_value=(sid, user)),
              patch.object(self.host, "_grant") as grant, patch.object(self.host, "getpass", return_value="test-only"),
              patch.object(self.host.sys, "stdin", MagicMock()), patch.object(self.host.security, "LogonUser"),
              patch.object(scm, "OpenSCManager"), patch.object(scm, "CloseServiceHandle"),
              patch.object(scm, "CreateService") as create,
              patch.object(scm, "QueryServiceStatusEx", return_value=self.state(scm.SERVICE_STOPPED))):
            self.assertEqual(w.manage("provision", account=user, port=8766)["state"], "STOPPED")
            args = create.call_args.args
            self.assertEqual(args[1], self.name)
            self.assertEqual(args[5], scm.SERVICE_AUTO_START)
            self.assertEqual(args[-2], user)
            payload = args[7].rsplit(" ", 1)[-1]
            self.assertEqual(service_config.decode(payload)[2:], (8766, False))
            grant.assert_called_once_with(create.return_value, sid)

    def test_deprovision_refuses_running_or_altered_service(self):
        w, scm = self.w, self.scm
        sid, user = self.host._account(None)
        payload = service_config.encode(self.host.security.ConvertSidToStringSid(sid), 8000, False)
        image = service_config.image(self.name, payload)
        with (patch.object(self.host, "_require_admin"), patch.object(scm, "OpenSCManager"),
              patch.object(scm, "OpenService"), patch.object(scm, "CloseServiceHandle"),
              patch.object(scm, "DeleteService") as delete,
              patch.object(scm, "QueryServiceStatusEx") as status,
              patch.object(self.host.security, "LookupAccountName", return_value=(sid, "", 1)),
              patch.object(scm, "QueryServiceConfig") as config):
            status.return_value = self.state(scm.SERVICE_RUNNING, 123)
            with self.assertRaises(ValueError):
                w.manage("deprovision")
            status.return_value = self.state(scm.SERVICE_STOPPED)
            config.return_value = (16, scm.SERVICE_AUTO_START, 1, "unexpected " + payload,
                                   None, 0, None, user, self.name)
            with self.assertRaises(ValueError):
                w.manage("deprovision")
            delete.assert_not_called()
            config.return_value = (16, scm.SERVICE_AUTO_START, 1, image,
                                   None, 0, None, user, self.name)
            self.assertEqual(w.manage("deprovision")["state"], "NOT_INSTALLED")
            delete.assert_called_once()


if __name__ == "__main__":
    unittest.main()
