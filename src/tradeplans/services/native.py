"""On-demand native services. The operating system owns process lifetimes."""
import base64
import csv
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys

from tradeplans import conf
from tradeplans.store.database import default_db_path


def service_name(strategy_id):
    key = f"{default_db_path()}\0{strategy_id}".encode()
    return "tradeplans-" + sha256(key).hexdigest()[:32]


def _run(*args, check=True):
    result = subprocess.run(args, capture_output=True, text=True, timeout=15)
    if check and result.returncode:
        if result.returncode == 5 or "access denied" in result.stderr.lower():
            raise PermissionError(args[0])
        raise RuntimeError(f"{args[0]} failed ({result.returncode})")
    return result


def identity():
    if sys.platform == "win32":
        return next(csv.reader([_run("whoami.exe", "/user", "/fo", "csv", "/nh").stdout.strip()]))[1]
    return str(os.getuid())


def service_settings():
    # Pass only explicit settings. Never copy the controller's entire environment.
    settings = {
        "TRADEPLANS_CONFIG_PATH": str(Path(conf.CONFIG_PATH).resolve()),
        "TRADEPLANS_DB_PATH": str(default_db_path()),
        "SCHWAB_KEYCHAIN_ACCOUNT": conf.KEYCHAIN_ACCOUNT,
        "SCHWAB_REDIRECT_URI": conf.REDIRECT_URI,
    }
    if conf.ENV_DIR:
        settings["TRADEPLANS_ENV_DIR"] = str(conf.ENV_DIR)
    from tradeplans.strategy_release import POINTER_ENV, configured_pointer
    if pointer := configured_pointer():
        settings[POINTER_ENV] = str(pointer)
    return settings


def command(name, *, owner=None):
    payload = json.dumps([owner or identity(), service_settings()]).encode()
    return [sys.executable, "-I", "-m", "tradeplans.service_host", name,
            base64.urlsafe_b64encode(payload).decode()]


def _unit(name):
    root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return root / "systemd/user" / (name + ".service")


def _plist(name):
    return Path.home() / "Library/LaunchAgents" / (name + ".plist")


def _domain():
    return f"gui/{os.getuid()}"


def _systemd_arg(arg):
    if any(ord(c) < 32 for c in arg):
        raise ValueError("Invalid service argument")
    return '"' + arg.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%').replace('$', '$$') + '"'


def install(name):
    args = command(name)
    if sys.platform == "win32":
        raise PermissionError("Use tradeplans services provision")
    mac = sys.platform == "darwin"
    path = _plist(name) if mac else _unit(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    if mac:
        content = plistlib.dumps(dict(Label=name, ProgramArguments=args,
                                      RunAtLoad=False, KeepAlive=False))
    else:
        invocation = " ".join(map(_systemd_arg, args))
        content = (f"[Service]\nType=exec\nExecStart={invocation}\nRestart=no\n"
                   "TimeoutStopSec=infinity\n").encode()
    with path.open("xb") as stream:
        stream.write(content)
    try:
        if mac:
            _run("launchctl", "bootstrap", _domain(), str(path))
        else:
            _run("systemctl", "--user", "daemon-reload")
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def start(name):
    if sys.platform == "win32":
        _run("sc.exe", "start", name)
    elif sys.platform == "darwin":
        _run("launchctl", "kickstart", _domain() + "/" + name)
    else:
        _run("systemctl", "--user", "start", name + ".service")


def _filetime_utc(ticks):
    # Keep all seven fractional digits, including for existing PowerShell records.
    seconds, fraction = divmod(ticks, 10_000_000)
    stamp = datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)
    return f"{stamp:%Y-%m-%dT%H:%M:%S}.{fraction:07d}Z"


def _windows_process_start(pid):
    import ctypes as c
    from ctypes.wintypes import BOOL, DWORD, FILETIME, HANDLE

    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [DWORD, BOOL, DWORD]
    kernel.OpenProcess.restype = HANDLE
    kernel.GetProcessTimes.argtypes = [HANDLE] + [c.POINTER(FILETIME)] * 4
    kernel.GetProcessTimes.restype = BOOL
    kernel.CloseHandle.argtypes = [HANDLE]
    kernel.CloseHandle.restype = BOOL
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        raise c.WinError(c.get_last_error())
    try:
        created, exited, system, user = FILETIME(), FILETIME(), FILETIME(), FILETIME()
        if not kernel.GetProcessTimes(handle, c.byref(created), c.byref(exited),
                                      c.byref(system), c.byref(user)):
            raise c.WinError(c.get_last_error())
        return _filetime_utc((created.dwHighDateTime << 32) | created.dwLowDateTime)
    finally:
        kernel.CloseHandle(handle)


def process_start(pid):
    """Read creation time from the OS, independently of the service database."""
    if not isinstance(pid, int) or pid <= 0:
        raise ValueError("Invalid worker PID")
    if sys.platform == "win32":
        return _windows_process_start(pid)
    value = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], check=True,
                           capture_output=True, text=True, timeout=5,
                           env={**os.environ, "TZ": "UTC", "LC_ALL": "C"}).stdout.strip()
    # BSD and procps both print ctime format. Avoid parsing translated month names.
    _, month, day, clock, year = value.split()
    number = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split().index(month) + 1
    return datetime(int(year), number, int(day), *map(int, clock.split(":")),
                    tzinfo=timezone.utc).isoformat()


def error_label(exc):
    """Never put raw subprocess arguments or exception text in a service record."""
    for field in ("winerror", "errno", "returncode"):
        code = getattr(exc, field, None)
        if isinstance(code, int):
            return f"{type(exc).__name__} ({field}={code})"
    return type(exc).__name__


def verification_error(row):
    """Return a specific reason if the manager and worker disagree."""
    expected = row["pid"]
    started = row["process_started_at"]
    try:
        actual = pid(row["service_name"])
    except Exception as exc:
        return f"Service PID query failed for expected PID {expected}: {error_label(exc)}"
    if not actual:
        return f"Service has no active PID (expected {expected})"
    if actual != expected:
        return f"Service PID mismatch: expected {expected}, observed {actual}"
    try:
        observed = process_start(actual)
    except Exception as exc:
        return f"Creation time query failed for PID {actual} (expected {started}): {error_label(exc)}"
    if not observed or observed != started:
        return f"Creation time mismatch for PID {actual}: expected {started}, observed {observed}"
    return None


def verified(row):
    return verification_error(row) is None


def pid(name):
    """Return None only on confirmed inactivity. Fail closed on manager errors."""
    if not re.fullmatch(r"tradeplans-(?:[0-9a-f]{32}|[0-9a-f]{24}-[0-9]{4})", name):
        raise ValueError("Invalid registered service name")
    if sys.platform == "win32":
        from .windows import pid as service_pid
        return service_pid(name)
    elif sys.platform == "darwin":
        output = _run("launchctl", "print", _domain() + "/" + name).stdout
        match = re.search(r"^\s*pid = (\d+)", output, re.M)
        value = match[1] if match else "0"
    else:
        value = _run("systemctl", "--user", "show", "-p", "MainPID",
                     "--value", name + ".service").stdout.strip()
    return int(value) or None


def absent(name):
    """Confirm an interrupted registration/removal left no service behind."""
    if sys.platform == "win32":
        return _run("sc.exe", "query", name, check=False).returncode == 1060
    if sys.platform == "darwin":
        _run("launchctl", "print", _domain())
        return (not _plist(name).exists() and
                _run("launchctl", "print", _domain() + "/" + name, check=False).returncode == 113)
    return (not _unit(name).exists() and
            _run("systemctl", "--user", "show", "-p", "LoadState", "--value",
                 name + ".service").stdout.strip() == "not-found")


def remove(name):
    if sys.platform == "win32":
        raise PermissionError("Use tradeplans services deprovision")
    elif sys.platform == "darwin":
        _run("launchctl", "bootout", _domain() + "/" + name)
        _plist(name).unlink(missing_ok=True)
    else:
        _unit(name).unlink(missing_ok=True)
        _run("systemctl", "--user", "daemon-reload")
