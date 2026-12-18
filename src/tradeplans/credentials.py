"""Native credential storage for the current OS user and TradePlans profile."""

from __future__ import annotations

import sys

from tradeplans import conf


class CredentialError(RuntimeError):
    """A native store could not be used. Never include backend error text."""


class _WindowsVault:
    """Replace one local, per-user generic credential per field on refresh."""

    def __init__(self):
        from win32ctypes.pywin32 import pywintypes, win32cred

        self.api = win32cred
        self.error = pywintypes.error

    def get_password(self, service: str, account: str) -> str | None:
        try:
            record = self.api.CredRead(service, self.api.CRED_TYPE_GENERIC)
        except self.error as exc:
            if exc.winerror == 1168:  # ERROR_NOT_FOUND
                return None
            raise
        return record["CredentialBlob"].decode("utf-16-le")

    def set_password(self, service: str, account: str, value: str) -> None:
        self.api.CredWrite(
            {
                "Type": self.api.CRED_TYPE_GENERIC,
                "TargetName": service,
                "UserName": account,
                "CredentialBlob": value,
                "Persist": self.api.CRED_PERSIST_LOCAL_MACHINE,
            }
        )


def _backend():
    # Explicit selection avoids third-party, null and plaintext fallback stores.
    if sys.platform == "darwin":
        from keyring.backends.macOS import Keyring
    elif sys.platform == "win32":
        return _WindowsVault()
    elif sys.platform == "linux":
        from keyring.backends.SecretService import Keyring
    else:
        raise CredentialError("No supported native credential store for this platform.")
    return Keyring()


def _service(account: str) -> str:
    namespace = conf.KEYCHAIN_ACCOUNT
    if not namespace or not account:
        raise CredentialError("Credential lookup identifiers must be nonempty.")
    if sys.platform == "win32":
        # WinVault uses a single primary target per service. Separate targets
        # prevent writes to one token from moving another token out of the way.
        return f"TradePlans/{namespace.encode().hex()}/{account.encode().hex()}"
    return namespace


def _access(account: str, value: str | None) -> str | None:
    service = _service(account)
    try:
        store = _backend()
        if value is None:
            return store.get_password(service, account)
        store.set_password(service, account, value)
    except CredentialError:
        raise
    except Exception:  # noqa: BLE001 - never expose arbitrary backend diagnostics
        hint = {
            "linux": "Check the session D-Bus and unlock the Secret Service collection.",
            "darwin": "Check Keychain access for this Python installation.",
            "win32": "Check Windows Credential Manager access for this user and credential size.",
        }.get(sys.platform, "Check the native credential store.")
        action = "read" if value is None else "write"
        raise CredentialError(f"Credential {action} failed. {hint}") from None
    return None


def read(account: str) -> str | None:
    """Return None only when the record is absent."""
    return _access(account, None)


def write(account: str, value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise CredentialError("Refusing to store an empty credential.")
    _access(account, value)
