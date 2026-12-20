"""Credential-free tunnel profile, protocol readiness and process lifecycle tests."""
import asyncio
from importlib.util import find_spec
import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import yaml

from tradeplans_deploy import cli
from tradeplans_deploy.tunnel import config, service_host

MCP_NAME = "tradeplans-mcp-" + "a" * 24


class TunnelConfigTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.exe = self.root / "tunnel-client.exe"
        self.exe.touch()
        self.key = self.root / "local-key"
        self.key.write_text("fake-value-not-a-real-key")
        self.profile = self.root / "tradeplans.yaml"
        self.data = {
            "control_plane": {"base_url": "https://api.openai.com",
                              "tunnel_id": "tunnel_" + "b" * 32,
                              "api_key": "file:" + str(self.key)},
            "health": {"listen_addr": "127.0.0.1:8080"},
            "mcp": {"server_urls": [{"channel": "main", "url": "http://127.0.0.1:8000/mcp"}]},
        }
        self.write_profile()

    def write_profile(self):
        self.profile.write_text(yaml.safe_dump(self.data), encoding="utf-8")

    def test_pinned_profile_and_nonsecret_image(self):
        self.assertEqual(config.validate_profile(self.profile, 8000), (self.profile, 8080, self.key))
        with patch.dict(os.environ, {config.EXE_ENV: str(self.exe)}):
            self.assertEqual(config.executable_path(), self.exe)
        payload = config.encode("owner", MCP_NAME, 8000, self.exe, self.profile, 8080, "warn")
        self.assertEqual(config.decode(payload), ("owner", MCP_NAME, 8000, self.exe, self.profile, 8080, "warn"))
        self.assertIn("tradeplans_deploy.tunnel.service_host", config.image(payload))
        self.assertNotIn("fake-value", config.image(payload))
        self.assertEqual(config.service_name(MCP_NAME), "tradeplans-tunnel-" + "a"*24)
        args = config.arguments(self.profile, 8080, "warn")
        self.assertEqual(args[:3], ["run", "--profile-file", str(self.profile)])
        self.assertIn("--log.http-raw-unsafe=false", args)
        self.assertNotIn(str(self.key), args)

    def test_reject_unsafe_profiles_without_echoing_secret(self):
        for bad in ("fake-literal-key", "env:CONTROL_PLANE_API_KEY", "file:relative"):
            self.data["control_plane"]["api_key"] = bad
            self.write_profile()
            with self.assertRaises(ValueError) as exc:
                config.validate_profile(self.profile, 8000)
            self.assertNotIn("fake-literal-key", str(exc.exception))
        self.data["control_plane"]["api_key"] = "file:" + str(self.key)
        self.write_profile()
        with self.assertRaises(ValueError):
            config.validate_profile(self.profile, 8001)
        self.data["health"]["listen_addr"] = "0.0.0.0:8080"
        self.write_profile()
        with self.assertRaises(ValueError):
            config.validate_profile(self.profile, 8000)

    def test_tunnel_launch_waits_for_mcp_and_passes_readiness_probe(self):
        stop = Event()
        ready = MagicMock()
        with (patch.object(service_host, "wait_for_mcp", return_value=True) as wait,
              patch.object(service_host.socket, "socket"),
              patch.object(service_host, "run_process") as run,
              patch.object(service_host, "tunnel_ready", return_value=True),
              patch.dict(os.environ, {"CONTROL_PLANE_API_KEY": "not-passed", "MCP_SERVER_URL": "wrong"})):
            order = MagicMock()
            order.attach_mock(wait, "wait")
            order.attach_mock(run, "run")
            check = MagicMock()
            service_host.run_tunnel(self.exe, self.profile, 8000, 8080, "warn", stop, ready, check_key=check)
            check.assert_called_once_with(self.key)
            self.assertEqual([c[0] for c in order.mock_calls], ["wait", "run"])
            self.assertTrue(run.call_args.kwargs["probe"]())
            self.assertNotIn("CONTROL_PLANE_API_KEY", run.call_args.kwargs["environment"])
            self.assertNotIn("MCP_SERVER_URL", run.call_args.kwargs["environment"])
            ready.assert_not_called()
        with (patch.object(service_host, "wait_for_mcp", side_effect=TimeoutError),
              patch.object(service_host, "run_process") as run):
            with self.assertRaises(TimeoutError):
                service_host.run_tunnel(self.exe, self.profile, 8000, 8080, "warn", stop, ready, check_key=MagicMock())
            run.assert_not_called()

    def test_never_launch_on_stop_or_occupied_health_port(self):
        stop = Event()
        with (patch.object(service_host, "wait_for_mcp", return_value=False),
              patch.object(service_host, "run_process") as run):
            service_host.run_tunnel(self.exe, self.profile, 8000, 8080, "warn", stop, MagicMock(), check_key=MagicMock())
            run.assert_not_called()
        with (patch.object(service_host, "wait_for_mcp", return_value=True),
              patch.object(service_host.socket, "socket") as sock,
              patch.object(service_host, "run_process") as run):
            sock.return_value.__enter__.return_value.bind.side_effect = OSError("occupied")
            with self.assertRaises(OSError):
                service_host.run_tunnel(self.exe, self.profile, 8000, 8080, "warn", stop, MagicMock(), check_key=MagicMock())
            run.assert_not_called()

    def test_wait_retries_and_stops(self):
        stop = Event()
        with patch.object(service_host, "mcp_ready", new=AsyncMock(side_effect=[False, True])) as probe:
            self.assertTrue(service_host.wait_for_mcp(8000, stop))
            self.assertEqual(probe.await_count, 2)
        stop.set()
        self.assertFalse(service_host.wait_for_mcp(8000, stop))

    def test_cli_tunnel_options(self):
        args = cli.build_parser().parse_args(["tunnel", "provision", "--account", "Tunnel",
                                             "--profile-file", str(self.profile), "--log-level", "warn"])
        self.assertEqual((args.component, args.command, args.log_level), ("tunnel", "provision", "warn"))


@unittest.skipUnless(find_spec("mcp"), "install the mcp extra")
class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_local_mcp_discovery(self):
        from tradeplans_deploy.mcp.service_host import serve_http
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        stop, started = Event(), asyncio.Event()
        task = asyncio.create_task(serve_http(port, False, stop, started.set))
        try:
            await asyncio.wait_for(started.wait(), 5)
            self.assertTrue(await service_host.mcp_ready(port))
        finally:
            stop.set()
            await asyncio.wait_for(task, 5)


@unittest.skipUnless(sys.platform == "win32", "Windows SCM adapter")
class TunnelWindowsTests(unittest.TestCase):
    def test_provision_dependency_and_protected_key(self):
        from tradeplans import windows_service as w
        from tradeplans_deploy.tunnel import windows
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (patch.object(w, "_require_admin"), patch.object(w, "query_definition") as query,
                  patch.object(windows.service_config, "service_name", return_value=MCP_NAME),
                  patch.object(windows.mcp_windows, "verify_definition", return_value=8000),
                  patch.object(config, "executable_path", return_value=root / "tunnel-client.exe"),
                  patch.object(config, "validate_profile", return_value=(root/"profile.yaml", 8080, root/"key")),
                  patch.object(w, "_account", return_value=("sid", "HOST\\Tunnel")),
                  patch.object(w.security, "ConvertSidToStringSid", return_value="owner"),
                  patch.object(w, "verify_key_acl") as acl,
                  patch.object(w, "provision") as provision):
                windows.manage("provision", account="Tunnel", profile_file=str(root/"profile.yaml"))
                query.assert_called_once_with(MCP_NAME)
                acl.assert_called_once_with(root/"key", "owner")
                self.assertEqual(provision.call_args.kwargs["dependencies"], (MCP_NAME,))
                self.assertTrue(provision.call_args.kwargs["restricted"])
                image = provision.call_args.args[2]("owner")
                self.assertEqual(config.decode(image.rsplit(" ", 1)[-1])[1], MCP_NAME)


if __name__ == "__main__":
    unittest.main()
