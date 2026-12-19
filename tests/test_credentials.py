"""Offline credential contracts and an opt-in disposable native round trip."""

import getpass
import io
import os
import sys
import traceback
import unittest
import uuid
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tradeplans import conf, credentials
from tradeplans.brokers.schwab import auth


class CredentialTests(unittest.TestCase):
    def test_mac_and_linux_keep_legacy_identifiers(self):
        for platform in ("darwin", "linux"):
            with (
                self.subTest(platform=platform),
                patch.object(credentials, "sys", SimpleNamespace(platform=platform)),
                patch.object(conf, "KEYCHAIN_ACCOUNT", "dev"),
                patch.object(credentials, "_backend") as factory,
            ):
                store = factory.return_value
                store.get_password.return_value = None
                self.assertIsNone(auth.get_secret("client_id"))
                store.get_password.assert_called_once_with(
                    "dev", conf.KEYCHAIN_SERVICE_CLIENT_ID
                )
                auth.set_secret("refresh_token", "new")
                store.set_password.assert_called_once_with(
                    "dev", conf.KEYCHAIN_SERVICE_REFRESH_TOKEN, "new"
                )

    def test_windows_replace_and_isolate(self):
        class WinError(Exception):
            winerror = 1168

        records = {}
        api = Mock(CRED_TYPE_GENERIC=1, CRED_PERSIST_LOCAL_MACHINE=2)

        def save(record):
            self.assertEqual(record["Persist"], 2)
            records[record["TargetName"]] = record["CredentialBlob"].encode("utf-16-le")

        def read(target, kind):
            if target not in records:
                raise WinError()
            return {"CredentialBlob": records[target]}

        api.CredWrite.side_effect = save
        api.CredRead.side_effect = read
        module = SimpleNamespace(
            win32cred=api, pywintypes=SimpleNamespace(error=WinError)
        )
        with (
            patch.dict(sys.modules, {"win32ctypes.pywin32": module}),
            patch.object(credentials, "sys", SimpleNamespace(platform="win32")),
            patch.object(conf, "KEYCHAIN_ACCOUNT", "dev"),
        ):
            self.assertIsNone(credentials.read("access"))
            credentials.write("access", "old")
            credentials.write("refresh", "other")
            credentials.write("access", "new-Ω")
            self.assertEqual(len(records), 2)
            self.assertEqual(credentials.read("access"), "new-Ω")
            self.assertEqual(credentials.read("refresh"), "other")
            with patch.object(conf, "KEYCHAIN_ACCOUNT", "uat"):
                self.assertIsNone(credentials.read("access"))
            WinError.winerror = 5
            with self.assertRaises(credentials.CredentialError):
                credentials.read("absent")

    def test_backend_failure_is_sanitized(self):
        with patch.object(credentials, "_backend") as factory:
            secret = uuid.uuid4().hex
            factory.return_value.set_password.side_effect = RuntimeError(secret)
            try:
                auth.set_secret("client_secret", secret)
            except auth.AuthError:
                self.assertNotIn(secret, traceback.format_exc())
            else:
                self.fail("write failure was ignored")
            factory.return_value.get_password.side_effect = RuntimeError("locked")
            with self.assertRaises(auth.AuthError):
                auth.status()

    def test_hidden_setup(self):
        from tradeplans.cli.commands import auth as command
        from tradeplans.cli.parser import build_parser

        parser = build_parser()
        for name, account in (
            ("client_id", conf.KEYCHAIN_SERVICE_CLIENT_ID),
            ("client_secret", conf.KEYCHAIN_SERVICE_CLIENT_SECRET),
            ("gmail_app_password", conf.KEYCHAIN_SERVICE_GMAIL_APP_PASSWORD),
        ):
            args = parser.parse_args(["auth", "set", name])
            with (
                patch.object(getpass, "getpass", return_value="private-value"),
                patch.object(credentials, "write") as write,
                redirect_stdout(io.StringIO()) as output,
            ):
                self.assertEqual(command.run(args), 0)
                write.assert_called_once_with(account, "private-value")
                self.assertNotIn("private-value", output.getvalue())

    def test_no_echo_fallback_or_empty_overwrite(self):
        from tradeplans.cli.commands import auth as command
        from tradeplans.cli.errors import CommandError
        from tradeplans.cli.parser import build_parser

        args = build_parser().parse_args(["auth", "set", "client_secret"])
        with patch.object(credentials, "_backend") as factory:
            with (
                patch.object(getpass, "getpass", side_effect=getpass.GetPassWarning),
                self.assertRaises(CommandError),
            ):
                command.run(args)
            with (
                patch.object(getpass, "getpass", return_value=""),
                self.assertRaises(auth.AuthError),
            ):
                command.run(args)
            factory.assert_not_called()

    @unittest.skipUnless(
        os.getenv("TRADEPLANS_TEST_NATIVE_STORE") == "1", "opt-in OS test"
    )
    def test_native_round_trip(self):
        account = "test_record"
        with patch.object(
            conf, "KEYCHAIN_ACCOUNT", "tradeplans-test-" + uuid.uuid4().hex
        ):
            self.assertIsNone(credentials.read(account))
            credentials.write(account, "sample")
            try:
                self.assertEqual(credentials.read(account), "sample")
                credentials.write(account, "replacement")
                self.assertEqual(credentials.read(account), "replacement")
            finally:
                store = credentials._backend()
                service = credentials._service(account)
                if sys.platform == "win32":
                    store.api.CredDelete(service, store.api.CRED_TYPE_GENERIC)
                else:
                    store.delete_password(service, account)
            self.assertIsNone(credentials.read(account))
