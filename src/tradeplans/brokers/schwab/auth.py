"""Schwab OAuth authentication using native credential storage and local callbacks."""
from __future__ import annotations

import base64
import getpass
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import warnings
import webbrowser
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from tradeplans import conf, credentials
from tradeplans.locks import file_lock, lock_path

AUTHORIZE_URL = "https://api.schwabapi.com/v1/oauth/authorize"
TOKEN_URL = "https://api.schwabapi.com/v1/oauth/token"

_KEYCHAIN_SERVICES = {
    "client_id": conf.KEYCHAIN_SERVICE_CLIENT_ID,
    "client_secret": conf.KEYCHAIN_SERVICE_CLIENT_SECRET,
    "access_token": conf.KEYCHAIN_SERVICE_ACCESS_TOKEN,
    "refresh_token": conf.KEYCHAIN_SERVICE_REFRESH_TOKEN,
    "access_expires_at": conf.KEYCHAIN_SERVICE_ACCESS_EXPIRES_AT,
}


class AuthError(RuntimeError):
    pass


def get_secret(name: str) -> str | None:
    try:
        return credentials.read(_KEYCHAIN_SERVICES[name])
    except credentials.CredentialError as exc:
        raise AuthError(str(exc)) from exc


def set_secret(name: str, value: str) -> None:
    try:
        credentials.write(_KEYCHAIN_SERVICES[name], value)
    except credentials.CredentialError as exc:
        raise AuthError(str(exc)) from exc


def _credentials() -> tuple[str, str]:
    client_id = get_secret("client_id")
    client_secret = get_secret("client_secret")
    if not client_id or not client_secret:
        raise AuthError("Run 'tradeplans auth set client_id' and 'tradeplans auth set client_secret' first.")
    return client_id, client_secret


def _token_request(data: dict[str, str]) -> dict:
    client_id, client_secret = _credentials()
    basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    request = urllib.request.Request(
        TOKEN_URL,
        data=urllib.parse.urlencode(data).encode(),
        headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=conf.HTTP_TIMEOUT_SECONDS) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        # Do not print token request payloads or credentials.
        raise AuthError(f"Schwab token endpoint returned HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise AuthError(f"Schwab token endpoint unavailable: {exc.reason}") from exc
    if not payload.get("access_token"):
        raise AuthError("Schwab token response did not contain an access_token")
    return payload


def _save_tokens(payload: dict, *, prior_refresh: str | None = None) -> str:
    # Schwab may rotate refresh tokens. Preserve the old token only if no new one is returned.
    refresh = payload.get("refresh_token") or prior_refresh
    expires_in = int(payload.get("expires_in", conf.ACCESS_TOKEN_FALLBACK_SECONDS))
    expiry = str(int(time.time()) + expires_in)
    if refresh:
        set_secret("refresh_token", refresh)
    set_secret("access_token", payload["access_token"])
    set_secret("access_expires_at", expiry)
    return expiry


def status() -> dict[str, object]:
    expires = get_secret("access_expires_at")
    try:
        seconds = int(expires) - int(time.time()) if expires else None
    except ValueError:
        seconds = None
    return {
        "credentials_configured": bool(get_secret("client_id") and get_secret("client_secret")),
        "access_token_present": bool(get_secret("access_token")),
        "refresh_token_present": bool(get_secret("refresh_token")),
        "access_token_seconds_remaining": seconds,
    }


# Automatic refresh calls the explicit refresh API under this same guard.
# Scope by credential namespace, even if two configs use different databases.
_token_owner = threading.local()


@contextmanager
def _token_guard():
    pid = os.getpid()
    if getattr(_token_owner, "pid", None) == pid:
        yield
        return
    path = lock_path(Path.home() / ".tradeplans" / "locks", "oauth", conf.KEYCHAIN_ACCOUNT)
    with file_lock(path, timeout=conf.HTTP_TIMEOUT_SECONDS * 2):
        _token_owner.pid = pid
        try:
            yield
        finally:
            _token_owner.pid = None


def refresh_access_token() -> str:
    with _token_guard():
        return _refresh_token()


def _refresh_token() -> str:
    refresh = get_secret("refresh_token")
    if not refresh:
        raise AuthError("No stored refresh token. Run 'auth login' interactively.")
    payload = _token_request({"grant_type": "refresh_token", "refresh_token": refresh})
    _save_tokens(payload, prior_refresh=refresh)
    return payload["access_token"]


def get_access_token(*, allow_interactive: bool = False) -> str:
    try:
        with _token_guard():
            return _access_token()
    except AuthError:
        if not allow_interactive:
            raise
    # Never hold the refresh lock while waiting for the browser.
    return login()


def _access_token() -> str:
    token = get_secret("access_token")
    expires = get_secret("access_expires_at")
    try:
        valid = token is not None and expires is not None and int(expires) > time.time() + conf.TOKEN_REFRESH_BUFFER_SECONDS
    except ValueError:
        valid = False
    if valid:
        return token
    return refresh_access_token()


def begin_authorization() -> tuple[str, str]:
    """Return the browser URL and the state to retain locally."""
    client_id, _ = _credentials()
    state = secrets.token_urlsafe(32)
    query = urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": conf.REDIRECT_URI,
        "response_type": "code",
        "state": state,
    })
    url = f"{AUTHORIZE_URL}?{query}"
    return url, state


def callback_code(callback_url: str, state: str) -> str:
    """Check the literal target before parsing. Decode the query exactly once."""
    target, _, query = callback_url.partition("?")
    if (target != conf.REDIRECT_URI or "#" in callback_url or len(callback_url) > 8192
            or not callback_url.isascii() or re.search(r"[\x00-\x20\x7f]|%(?![a-fA-F0-9]{2})", callback_url)):
        raise AuthError("Invalid OAuth callback")
    try:
        params = urllib.parse.parse_qs(query, keep_blank_values=True, strict_parsing=True,
                                      errors="strict", max_num_fields=16)
    except ValueError:
        raise AuthError("Invalid OAuth query") from None
    states = params.get("state", [])
    if len(states) != 1 or not states[0].isascii() or not secrets.compare_digest(states[0], state):
        raise AuthError("Invalid OAuth state")
    if "error" in params:
        raise AuthError("Schwab authorization denied")
    codes = params.get("code", [])
    if len(codes) != 1 or not re.fullmatch(r"[!-~]+", codes[0]):
        raise AuthError("Invalid authorization code")
    return codes[0]


def complete_authorization(code: str) -> str:
    """Exchange a validated code under the same guard as automatic refresh."""
    with _token_guard():
        payload = _token_request({
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": conf.REDIRECT_URI,
        })
        for key in ("access_token", "refresh_token"):
            if not isinstance(payload.get(key), str) or not payload[key].strip():
                raise AuthError("Incomplete Schwab token response")
        expiry = _save_tokens(payload)
        if (get_secret("access_expires_at") != expiry
                or any(get_secret(key) != payload[key] for key in ("access_token", "refresh_token"))):
            raise AuthError("Credential verification failed")
        return payload["access_token"]


def _manual_login(url: str, state: str, timeout: int) -> str:
    """Accept a callback from an existing HTTPS receiver without binding a socket."""
    deadline = time.monotonic() + timeout
    print("Opening Schwab authorization in your browser...")
    print(f"Copy the full callback URL from {conf.REDIRECT_URI} and paste it below.")
    if not webbrowser.open(url):
        print(f"Open this authorization URL in your browser: {url}")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            callback_url = getpass.getpass("Paste callback URL (hidden): ")
    except (EOFError, getpass.GetPassWarning):
        raise AuthError("A terminal with hidden input is required.") from None
    except KeyboardInterrupt:
        raise AuthError("Schwab authorization cancelled") from None
    if time.monotonic() >= deadline:
        raise AuthError("Timed out waiting for Schwab OAuth callback")
    return complete_authorization(callback_code(callback_url, state))


def login(*, timeout: int = conf.LOGIN_TIMEOUT_SECONDS, manual: bool = False) -> str:
    url, state = begin_authorization()
    if manual:
        return _manual_login(url, state, timeout)
    outcome: dict[str, str] = {}
    completed = threading.Event()

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path != "/callback":
                self.send_error(404)
                return
            params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            received_state = params.get("state", [""])[0]
            if not received_state.isascii() or not secrets.compare_digest(received_state, state):
                self.send_error(400, "Invalid OAuth state")
                return
            if "error" in params:
                outcome["error"] = "Schwab authorization denied"
            elif "code" in params:
                try:
                    outcome["code"] = callback_code(conf.REDIRECT_URI + "?" + parsed.query, state)
                except AuthError:
                    self.send_error(400, "Invalid OAuth callback")
                    return
            else:
                self.send_error(400, "Missing authorization code")
                return
            body = b"Schwab authorization received. You may close this tab."
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            completed.set()

        def log_message(self, format, *args):
            # OAuth codes are in query strings; never log callback URLs.
            pass

    try:
        server = HTTPServer((conf.CALLBACK_HOST, conf.CALLBACK_PORT), CallbackHandler)
    except OSError as exc:
        raise AuthError(f"Cannot listen on {conf.CALLBACK_HOST}:{conf.CALLBACK_PORT}: {exc}") from exc
    server.timeout = conf.CALLBACK_POLL_SECONDS
    print("Opening Schwab authorization in your browser...")
    print(f"Waiting up to {timeout} seconds for HTTPS callback at {conf.REDIRECT_URI}")
    try:
        webbrowser.open(url)
        deadline = time.monotonic() + timeout
        while not completed.is_set() and time.monotonic() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    if not completed.is_set():
        raise AuthError("Timed out waiting for Schwab OAuth callback")
    if "error" in outcome:
        raise AuthError(outcome["error"])
    return complete_authorization(outcome["code"])
