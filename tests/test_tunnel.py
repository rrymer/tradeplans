"""Credential-free tunnel profile, protocol readiness and process lifecycle tests."""
import asyncio
from contextlib import redirect_stdout
from importlib.util import find_spec
from io import StringIO
import json
import os
from pathlib import Path
import socket
import ssl
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import yaml

from tradeplans_deploy import cli, loopback_tls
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
            "mcp": {"server_urls": [{"channel": "main", "url": "https://127.0.0.1:8000/mcp"}]},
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
        for flag, filename in [("--ca-bundle", "ca.crt"), ("--mcp.client-cert", "client.crt"),
                               ("--mcp.client-key", "client.key")]:
            self.assertEqual(args[args.index(flag) + 1], str(loopback_tls.ROOT / filename))
        self.data["mcp"]["server_urls"][0]["url"] = "http://127.0.0.1:8000/mcp"
        self.write_profile()
        with self.assertRaises(ValueError):
            config.validate_profile(self.profile, 8000)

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
            self.assertEqual([c.args[0] for c in check.call_args_list],
                             [self.key, loopback_tls.ROOT / "client.key"])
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

    def test_local_diagnostic_classifies_failures_without_echoing_messages(self):
        failure = ExceptionGroup("secret", [ImportError("secret DLL"), TimeoutError("secret")])
        for outcome, expected in (
            (True, {"ready": True, "detail": "READY"}),
            (False, {"ready": False, "detail": "SERVICE_STATUS_NOT_FOUND"}),
            (failure, {"ready": False, "detail": "DEPENDENCY_IMPORT_FAILED"}),
            (PermissionError("secret"), {"ready": False, "detail": "ACCESS_DENIED"}),
            (FileNotFoundError("secret"), {"ready": False, "detail": "FILE_NOT_FOUND"}),
            (ssl.SSLError("secret"), {"ready": False, "detail": "TLS_FAILED"}),
            (ConnectionRefusedError("secret"), {"ready": False, "detail": "CONNECTION_FAILED"}),
            (TimeoutError("secret"), {"ready": False, "detail": "TIMEOUT"}),
            (RuntimeError("secret"), {"ready": False, "detail": "MCP_HANDSHAKE_FAILED"}),
        ):
            with self.subTest(detail=expected["detail"]):
                with patch.object(service_host, "mcp_ready", new=AsyncMock(side_effect=[outcome])) as probe:
                    output = StringIO()
                    with redirect_stdout(output):
                        code = cli.main(["tunnel", "check-mcp", "--port", "8123"])
                    self.assertEqual(json.loads(output.getvalue()), expected)
                    self.assertEqual(code, 0 if expected["ready"] else 1)
                    self.assertNotIn("secret", output.getvalue())
                    probe.assert_awaited_once_with(8123)

    def test_readiness_timeout_has_safe_reason(self):
        stop = Event()
        with (patch.object(service_host, "mcp_ready", new=AsyncMock(side_effect=ImportError("secret DLL"))),
              patch.object(service_host, "time", MagicMock(monotonic=MagicMock(side_effect=[0, 10])))):
            with self.assertRaisesRegex(TimeoutError, "DEPENDENCY_IMPORT_FAILED") as caught:
                service_host.wait_for_mcp(8000, stop)
            self.assertNotIn("secret", str(caught.exception))

    def test_cli_tunnel_options(self):
        args = cli.build_parser().parse_args(["tunnel", "provision", "--account", "Tunnel",
                                             "--profile-file", str(self.profile), "--log-level", "warn"])
        self.assertEqual((args.component, args.command, args.log_level), ("tunnel", "provision", "warn"))


@unittest.skipUnless(find_spec("mcp"), "install the mcp extra")
class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_local_mcp_discovery(self):
        from tradeplans_deploy.mcp.service_host import serve_http
        if not shutil.which("openssl"):
            self.skipTest("OpenSSL executable required")
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(loopback_tls, "ROOT", root))

        def run(*args):
            subprocess.run(["openssl", *args], cwd=root, check=True, capture_output=True)

        run("req", "-new", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "2",
            "-subj", "/CN=Test CA", "-addext", "basicConstraints=critical,CA:TRUE",
            "-keyout", "ca.key", "-out", "ca.crt")
        for role in ("server", "client"):
            run("req", "-new", "-nodes", "-newkey", "rsa:2048", "-subj", "/CN=" + role,
                "-keyout", role + ".key", "-out", role + ".csr")
            (root / "ext").write_text("subjectAltName=IP:127.0.0.1\nextendedKeyUsage=" + role + "Auth\n")
            run("x509", "-req", "-in", role + ".csr", "-CA", "ca.crt", "-CAkey", "ca.key",
                "-CAcreateserial", "-extfile", "ext", "-out", role + ".crt")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        stop, started = Event(), asyncio.Event()
        task = asyncio.create_task(serve_http(port, False, stop, started.set))
        try:
            await asyncio.wait_for(started.wait(), 5)
            self.assertTrue(await service_host.mcp_ready(port))
            import httpx2
            await self.check_bridge_over_tls(root, port)
            no_cert = ssl.create_default_context(cafile=str(root / "ca.crt"))
            wrong_ca = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            wrong_ca.load_cert_chain(root / "client.crt", root / "client.key")
            invalid_client = ssl.create_default_context(cafile=str(root / "ca.crt"))
            invalid_client.load_cert_chain(root / "server.crt", root / "server.key")
            for scheme, context in [("https", no_cert), ("https", wrong_ca),
                                    ("https", invalid_client), ("http", True)]:
                async with httpx2.AsyncClient(verify=context, trust_env=False, timeout=3) as client:
                    with self.assertRaises(httpx2.TransportError):
                        await client.get(f"{scheme}://127.0.0.1:{port}/mcp")
            self.assertTrue(await service_host.mcp_ready(port))
        finally:
            stop.set()
            await asyncio.wait_for(task, 5)


    async def check_bridge_over_tls(self, root, port):
        import httpx2
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client
        from tradeplans import strategy_release as selector
        from tradeplans.store import database
        from tradeplans_deploy.integrator.bridge import Bridge, ENV

        home, private = root / "UAT", root / "private"
        private.mkdir()
        info = home / "releases" / "baseline" / selector.PACKAGES / "tradeplans-1.0.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text("Name: tradeplans\nVersion: 1.0\n", encoding="ascii")
        bridge = Bridge(home, private)
        bridge.pointer.write_text("baseline", encoding="ascii")
        bridge.reconcile()
        self.enterContext(patch.dict(os.environ, {ENV: str(private), selector.POINTER_ENV: str(bridge.pointer)}))
        self.enterContext(patch.object(database, "default_db_path", return_value=bridge.db))
        async with httpx2.AsyncClient(verify=loopback_tls.client_context(), trust_env=False, timeout=5) as client:
            async with streamable_http_client(f"https://127.0.0.1:{port}/mcp", http_client=client) as streams:
                async with ClientSession(*streams) as session:
                    await session.initialize()
                    names = {tool.name for tool in (await session.list_tools()).tools}
                    self.assertTrue({"approve_release", "deploy_release", "release_status", "rollback"} <= names)
                    result = await session.call_tool("release_status", {})
                    self.assertEqual(result.structured_content["selected_version"], "1.0")
                    self.assertEqual(result.structured_content["requests"][0]["request_id"], "baseline")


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
