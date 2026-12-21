"""Synthetic callbacks only. No network, real vault, service or broker."""
from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec
from threading import Event
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from tradeplans.brokers.schwab import auth


@unittest.skipUnless(find_spec("mcp"), "requires mcp extra")
class RemoteAuthorization(unittest.TestCase):
    def setUp(self):
        from tradeplans_deploy.mcp import server
        self.server = server
        self.enterContext(patch.object(server, "_pending", {}))
        self.verify = self.enterContext(patch.object(server, "_verify_profile"))
        self.enterContext(patch.object(auth.conf, "REDIRECT_URI", "https://127.0.0.1/callback"))
        self.vault = dict(client_id="app", client_secret="private-value")
        self.enterContext(patch.object(auth, "get_secret", side_effect=self.vault.get))
        self.write = self.enterContext(patch.object(auth, "set_secret", side_effect=self.vault.__setitem__))
        self.request = self.enterContext(patch.object(auth, "_token_request", return_value={
            "access_token": "access-value", "refresh_token": "refresh-value", "expires_in": 1800}))
        self.guard = self.enterContext(patch.object(auth, "_token_guard"))

    def begin(self):
        result = self.server.begin_authorization()
        self.assertEqual(result["expires_in"], 180)
        query = parse_qs(urlsplit(result["authorization_url"]).query)
        self.assertEqual(query["redirect_uri"], [auth.conf.REDIRECT_URI])
        self.assertNotIn("private-value", str(result))
        return auth.conf.REDIRECT_URI + "?code=test%2B%3D&session=x&state=" + query["state"][0]

    def test_success_and_replay(self):
        callback = self.begin()
        self.assertEqual(self.server.begin_authorization()["code"], "ALREADY_ACTIVE")
        self.assertTrue(self.server.authorization_status()["pending"])
        self.assertEqual(self.server.complete_authorization(callback), {"code": "OK"})
        self.guard.return_value.__enter__.assert_called_once()
        self.request.assert_called_once_with(dict(grant_type="authorization_code", code="test+=",
                                                  redirect_uri=auth.conf.REDIRECT_URI))
        self.assertEqual(self.vault["refresh_token"], "refresh-value")
        status = self.server.authorization_status()
        self.assertTrue(status["access_token_present"])
        self.assertNotIn("-value", str(status))
        self.assertEqual(self.server.complete_authorization(callback)["code"], "NO_PENDING_SESSION")
        self.request.assert_called_once()

    def test_expiry_and_cancel(self):
        with patch.object(self.server.time, "monotonic", return_value=1) as clock:
            url = self.begin()
            clock.return_value = 181
            self.assertEqual(self.server.complete_authorization(url)["code"], "NO_PENDING_SESSION")
        url = self.begin()
        self.assertTrue(self.server.cancel_authorization()["cancelled"])
        self.assertFalse(self.server.authorization_status()["pending"])
        self.assertEqual(self.server.complete_authorization(url)["code"], "NO_PENDING_SESSION")
        self.request.assert_not_called()

    def test_invalid_is_terminal(self):
        for change in (lambda u: u+"wrong", lambda u: u+"&code=other", lambda u: u+"&state=x",
                       lambda u: u+"&error=denied", lambda u: u+"#", lambda u: u.replace("https", "http"),
                       lambda u: u.replace("/callback", ":443/callback"), lambda u: u.replace("127", "user@127"),
                       lambda u: u.replace("callback", "other"), lambda u: u.replace("code=", "no="),
                       lambda u: u.replace("test%2B%3D", ""), lambda u: u.replace("test", "%ZZ"),
                       lambda u: u.replace("test", "%00"), lambda u: "malformed"):
            url = self.begin()
            self.assertEqual(self.server.complete_authorization(change(url))["code"], "AUTHORIZATION_FAILED")
            self.assertFalse(self.server.authorization_status()["pending"])
        self.request.assert_not_called()

    def test_persistence_and_exchange_failure(self):
        for mock in (self.request, self.write):
            mock.side_effect = RuntimeError("private-value")
            result = self.server.complete_authorization(self.begin())
            self.assertEqual(result["code"], "AUTHORIZATION_FAILED")
            self.assertNotIn("private-value", str(result))
            self.assertFalse(self.server.authorization_status()["pending"])
            mock.side_effect = None
        # Silent failure to write must also fail read-back.
        self.assertEqual(self.server.complete_authorization(self.begin())["code"], "AUTHORIZATION_FAILED")

    def test_profile_change(self):
        url = self.begin()
        self.verify.side_effect = PermissionError("private-value")
        self.assertEqual(self.server.complete_authorization(url)["code"], "AUTHORIZATION_FAILED")
        self.request.assert_not_called()
        self.assertEqual(self.server.begin_authorization(), {"code": "PROFILE_UNAVAILABLE"})

    def test_concurrent_completion(self):
        entered, release = Event(), Event()
        def exchange(data):
            entered.set()
            release.wait(5)
            return self.request.return_value
        self.request.side_effect = exchange
        url = self.begin()
        with ThreadPoolExecutor(1) as executor:
            first = executor.submit(self.server.complete_authorization, url)
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(self.server.complete_authorization(url)["code"], "NO_PENDING_SESSION")
                self.assertEqual(self.server.cancel_authorization()["code"], "IN_PROGRESS")
                self.assertEqual(self.server.begin_authorization()["code"], "ALREADY_ACTIVE")
            finally:
                release.set()
            self.assertEqual(first.result(), {"code": "OK"})
        self.request.assert_called_once()


@unittest.skipUnless(find_spec("mcp"), "requires mcp extra")
class ProfileChecks(unittest.TestCase):
    def test_scm_checks_every_slot(self):
        import tradeplans
        from tradeplans import services
        from tradeplans_deploy.mcp.server import _verify_profile
        scm, windows = Mock(), Mock()
        scm.query_definition.return_value = (0, 0, 0, "image")
        with patch.object(tradeplans, "windows_service", scm, create=True), \
             patch.object(services, "windows", windows, create=True), \
             patch.object(services.native, "identity", return_value="sid"), \
             patch.object(services.pool, "inventory", return_value={"a": "STOPPED", "b": "RUNNING"}) as pool:
            _verify_profile()
            scm.verify_runtime.assert_called_once_with("sid")
            self.assertEqual(scm.verify_owner.call_count, 2)
            self.assertEqual(windows._configured_operator.call_count, 2)
            windows._configured_operator.side_effect = ValueError()
            with self.assertRaises(ValueError):
                _verify_profile()
            pool.return_value = {}
            with self.assertRaises(PermissionError):
                _verify_profile()


@unittest.skipUnless(find_spec("mcp"), "requires mcp extra")
class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_callback_over_mcp(self):
        from mcp import Client
        from tradeplans_deploy.mcp import server

        vault = {"client_id": "app", "client_secret": "sample-secret"}
        with patch.object(server, "_verify_profile"), patch.object(server, "_pending", {}), \
             patch.object(auth, "get_secret", side_effect=vault.get), \
             patch.object(auth, "set_secret", side_effect=vault.__setitem__), \
             patch.object(auth, "_token_guard"), patch.object(auth, "_token_request", return_value={
                 "access_token": "sample-access", "refresh_token": "sample-refresh"}):
            async with Client(server.server) as client:
                start = await client.call_tool("begin_authorization", {})
                state = parse_qs(urlsplit(start.structured_content["authorization_url"]).query)["state"][0]
                callback = auth.conf.REDIRECT_URI + "?code=sample-code&state=" + state
                bad = await client.call_tool("complete_authorization", {"callback_url": [callback]})
                self.assertTrue(bad.is_error)
                self.assertNotIn("sample-", str(bad))
                result = await client.call_tool("complete_authorization", {"callback_url": callback})
                self.assertEqual(result.structured_content, {"code": "OK"})
                self.assertNotIn("sample-", str(result))
                self.assertEqual(vault["refresh_token"], "sample-refresh")


class InteractiveTests(unittest.TestCase):
    def test_browser_login(self):
        from io import BytesIO
        from types import SimpleNamespace

        def receive():
            request = SimpleNamespace(makefile=lambda *args: BytesIO(
                b"GET /callback?code=local%2B&state=valid HTTP/1.0\r\n\r\n"), sendall=Mock())
            handler = factory.call_args.args[1]
            handler(request, ("127.0.0.1", 1), factory.return_value)

        with patch.object(auth, "begin_authorization", return_value=("url", "valid")), \
             patch.object(auth, "complete_authorization", return_value="access") as exchange, \
             patch.object(auth, "HTTPServer") as factory, patch.object(auth.webbrowser, "open") as browser:
            factory.return_value.handle_request.side_effect = receive
            self.assertEqual(auth.login(), "access")
            browser.assert_called_once_with("url")
            exchange.assert_called_once_with("local+")
            factory.return_value.server_close.assert_called_once()
