import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch
from tradeplans.brokers.schwab import auth


class AuthTests(unittest.TestCase):
    def test_cached_token_is_used_without_refresh(self):
        secrets = {'access_token': 'cached', 'access_expires_at': str(int(time.time()) + 500)}
        with patch.object(auth, 'get_secret', side_effect=secrets.get), \
             patch.object(auth, 'refresh_access_token') as refresh:
            self.assertEqual(auth.get_access_token(), 'cached')
            refresh.assert_not_called()

    def test_expired_token_triggers_refresh(self):
        secrets = {'access_token': 'old', 'access_expires_at': '1'}
        with patch.object(auth, 'get_secret', side_effect=secrets.get), \
             patch.object(auth, 'refresh_access_token', return_value='new') as refresh:
            self.assertEqual(auth.get_access_token(), 'new')
            refresh.assert_called_once_with()

    def test_near_expiry_triggers_refresh(self):
        secrets = {'access_token': 'old', 'access_expires_at': str(int(time.time()) + 30)}
        with patch.object(auth, 'get_secret', side_effect=secrets.get), \
             patch.object(auth, 'refresh_access_token', return_value='new'):
            self.assertEqual(auth.get_access_token(), 'new')

    def test_invalid_expiry_triggers_refresh(self):
        secrets = {'access_token': 'old', 'access_expires_at': 'garbage'}
        with patch.object(auth, 'get_secret', side_effect=secrets.get), \
             patch.object(auth, 'refresh_access_token', return_value='new'):
            self.assertEqual(auth.get_access_token(), 'new')

    def test_missing_refresh_token_fails_without_browser(self):
        with patch.object(auth, 'get_secret', return_value=None), \
             patch.object(auth, 'login') as login:
            with self.assertRaises(auth.AuthError):
                auth.get_access_token()
            login.assert_not_called()

    def test_refresh_rotates_and_persists_credentials(self):
        saved = {}
        with patch.object(auth, 'get_secret', return_value='old-refresh'), \
             patch.object(auth, '_token_request', return_value={
                 'access_token': 'new-access', 'refresh_token': 'new-refresh', 'expires_in': 1800,
             }) as token_request, \
             patch.object(auth, 'set_secret', side_effect=saved.__setitem__):
            self.assertEqual(auth.refresh_access_token(), 'new-access')
        token_request.assert_called_once_with({'grant_type': 'refresh_token', 'refresh_token': 'old-refresh'})
        self.assertEqual(saved['access_token'], 'new-access')
        self.assertEqual(saved['refresh_token'], 'new-refresh')
        self.assertGreater(int(saved['access_expires_at']), int(time.time()) + 1700)

    def test_refresh_preserves_existing_refresh_token_when_not_rotated(self):
        saved = {}
        with patch.object(auth, 'get_secret', return_value='old-refresh'), \
             patch.object(auth, '_token_request', return_value={'access_token': 'fresh'}), \
             patch.object(auth, 'set_secret', side_effect=saved.__setitem__):
            auth.refresh_access_token()
        self.assertEqual(saved['refresh_token'], 'old-refresh')

    def test_token_failure_never_uses_browser_by_default(self):
        with patch.object(auth, 'get_secret', return_value=None), \
             patch.object(auth, 'refresh_access_token', side_effect=auth.AuthError('invalid grant')), \
             patch.object(auth, 'login') as login:
            with self.assertRaises(auth.AuthError):
                auth.get_access_token()
            login.assert_not_called()


class ManualLoginTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(auth.conf, "REDIRECT_URI", "https://127.0.0.1/callback"))
        self.enterContext(patch.object(auth, "begin_authorization", return_value=("url", "valid")))
        self.browser = self.enterContext(patch.object(auth.webbrowser, "open", return_value=True))
        self.server = self.enterContext(patch.object(auth, "HTTPServer"))
        self.prompt = self.enterContext(patch.object(auth.getpass, "getpass", return_value=(
            auth.conf.REDIRECT_URI + "?code=local%2B&state=valid")))
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.vault = {"client_id": "app", "client_secret": "secret"}
        self.enterContext(patch.object(auth, "get_secret", side_effect=self.vault.get))
        self.enterContext(patch.object(auth, "set_secret", side_effect=self.vault.__setitem__))
        self.enterContext(patch.object(auth, "_token_guard"))
        self.exchange = self.enterContext(patch.object(auth, "_token_request", return_value={
            "access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 1800}))

    def tearDown(self):
        self.server.assert_not_called()
        self.assertNotIn("code=local", self.output.getvalue())
        self.assertNotIn("new-access", self.output.getvalue())
        self.assertNotIn("new-refresh", self.output.getvalue())

    def test_manual_login_validates_and_persists(self):
        self.assertEqual(auth.login(manual=True), "new-access")
        self.browser.assert_called_once_with("url")
        self.prompt.assert_called_once_with("Paste callback URL (hidden): ")
        self.exchange.assert_called_once_with({
            "grant_type": "authorization_code", "code": "local+",
            "redirect_uri": auth.conf.REDIRECT_URI})
        self.assertEqual(self.vault["refresh_token"], "new-refresh")
        self.assertEqual(self.vault["access_token"], "new-access")
        self.assertGreater(int(self.vault["access_expires_at"]), int(time.time()))

    def test_manual_login_rejects_invalid_callback(self):
        for callback in (
            auth.conf.REDIRECT_URI + "?code=local&state=wrong",
            "https://127.0.0.1/other?code=local&state=valid",
            auth.conf.REDIRECT_URI + "?code=local&state=valid&code=duplicate",
            auth.conf.REDIRECT_URI + "?error=access_denied&state=valid",
        ):
            with self.subTest(callback=callback):
                self.prompt.return_value = callback
                with self.assertRaises(auth.AuthError):
                    auth.login(manual=True)
        self.exchange.assert_not_called()

    def test_manual_login_expiry(self):
        with patch.object(auth.time, "monotonic", side_effect=[0, 180]):
            with self.assertRaisesRegex(auth.AuthError, "Timed out"):
                auth.login(manual=True, timeout=180)
        self.exchange.assert_not_called()

    def test_manual_login_cancellation_and_hidden_input_required(self):
        for error in (EOFError, auth.getpass.GetPassWarning, KeyboardInterrupt):
            with self.subTest(error=error):
                self.prompt.side_effect = error
                with self.assertRaises(auth.AuthError):
                    auth.login(manual=True)
        self.exchange.assert_not_called()

    def test_manual_login_browser_fallback(self):
        self.browser.return_value = False
        auth.login(manual=True)
        self.assertIn("Open this authorization URL in your browser: url", self.output.getvalue())

    def test_manual_login_reports_persistence_failure(self):
        with patch.object(auth, "set_secret", side_effect=auth.AuthError("Cannot save credential")):
            with self.assertRaisesRegex(auth.AuthError, "Cannot save credential"):
                auth.login(manual=True)


class AuthCLITests(unittest.TestCase):
    def test_manual_flag_is_opt_in(self):
        from tradeplans.cli.parser import build_parser
        from tradeplans.cli.commands import auth as command

        with patch("tradeplans.cli.parser.version", return_value="0.5.1"):
            parser = build_parser()
        for options, manual in (([], False), (["--manual"], True)):
            with self.subTest(manual=manual), patch.object(auth, "login") as login, \
                 redirect_stdout(StringIO()) as output:
                args = parser.parse_args(["auth", "login", *options])
                self.assertEqual(command.run(args), 0)
                login.assert_called_once_with(manual=manual)
                self.assertIn("Schwab authorization successful.", output.getvalue())
