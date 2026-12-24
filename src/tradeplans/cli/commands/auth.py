"""auth command handlers."""
from __future__ import annotations

import argparse
import getpass
import warnings

from tradeplans import conf, credentials
from tradeplans.cli.errors import CommandError


def run(args: argparse.Namespace) -> int:
    if args.command == "auth":
        if args.auth_command == "set":
            from tradeplans.brokers.schwab.auth import set_secret

            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("error", getpass.GetPassWarning)
                    value = getpass.getpass(f"{args.name}: ")
            except (EOFError, getpass.GetPassWarning):
                raise CommandError("A terminal with hidden input is required.") from None
            if args.name == "gmail_app_password":
                try:
                    credentials.write(conf.KEYCHAIN_SERVICE_GMAIL_APP_PASSWORD, value)
                except credentials.CredentialError as exc:
                    raise CommandError(str(exc)) from exc
            else:
                set_secret(args.name, value)
            print(f"Stored {args.name}.")
            return 0

        if args.auth_command == "login":
            from tradeplans.brokers.schwab.auth import login
            login(manual=args.manual)
            print("Schwab authorization successful.")
            return 0

        if args.auth_command == "status":
            from tradeplans.brokers.schwab.auth import status
            for key, value in status().items():
                print(f"{key}: {value}")
            return 0

        if args.auth_command == "refresh":
            from tradeplans.brokers.schwab.auth import refresh_access_token, status

            refresh_access_token()
            remaining = status()["access_token_seconds_remaining"]

            print("Schwab access token refreshed successfully.")
            print(f"Expires in: {remaining} seconds")
            return 0
    raise CommandError("Unknown command")
