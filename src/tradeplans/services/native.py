"""On-demand native services. The operating system owns process lifetimes."""
import base64
import csv
from datetime import datetime, timezone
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


def command(name):
    # Pass only explicit settings. Never copy the controller's entire environment.
    settings = {
        "TRADEPLANS_CONFIG_PATH": str(Path(conf.CONFIG_PATH).resolve()),
        "TRADEPLANS_DB_PATH": str(default_db_path()),
        "SCHWAB_KEYCHAIN_ACCOUNT": conf.KEYCHAIN_ACCOUNT,
        "SCHWAB_REDIRECT_URI": conf.REDIRECT_URI,
    }
    if conf.ENV_DIR:
        settings["TRADEPLANS_ENV_DIR"] = str(conf.ENV_DIR)
    payload = json.dumps([identity(), settings]).encode()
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
        # No password is sent through the CLI. Configure Log On locally before use.
        _run("sc.exe", "create", name, "binPath=", subprocess.list2cmdline(args),
             "start=", "demand", "obj=", r"NT AUTHORITY\LocalService")
        return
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


def process_start(pid):
    """Read creation time from the OS, independently of the service database."""
    if not isinstance(pid, int) or pid <= 0:
        raise ValueError("Invalid worker PID")
    if sys.platform == "win32":
        command = (f"[System.Diagnostics.Process]::GetProcessById({pid})"
                   ".StartTime.ToUniversalTime().ToString('o')")
        return _run("powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command).stdout.strip()
    value = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], check=True,
                           capture_output=True, text=True, timeout=5,
                           env={**os.environ, "TZ": "UTC", "LC_ALL": "C"}).stdout.strip()
    # BSD and procps both print ctime format. Avoid parsing translated month names.
    _, month, day, clock, year = value.split()
    number = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split().index(month) + 1
    return datetime(int(year), number, int(day), *map(int, clock.split(":")),
                    tzinfo=timezone.utc).isoformat()


def verified(row):
    actual = pid(row["service_name"])
    return bool(actual and actual == row["pid"] and
                row["process_started_at"] == process_start(actual))


def pid(name):
    """Return None only on confirmed inactivity. Fail closed on manager errors."""
    if not re.fullmatch(r"tradeplans-[0-9a-f]{32}", name):
        raise ValueError("Invalid registered service name")
    if sys.platform == "win32":
        result = _run("powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                      f"(Get-CimInstance Win32_Service -Filter \"Name='{name}'\" -ErrorAction Stop).ProcessId")
        value = result.stdout.strip() or "0"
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
        _run("sc.exe", "delete", name)
    elif sys.platform == "darwin":
        _run("launchctl", "bootout", _domain() + "/" + name)
        _plist(name).unlink(missing_ok=True)
    else:
        _unit(name).unlink(missing_ok=True)
        _run("systemctl", "--user", "daemon-reload")
