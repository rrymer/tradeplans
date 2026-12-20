"""SCM operations for one MCP HTTP service per TradePlans database."""

from getpass import getpass
import sys
import time

from tradeplans.mcp import service_config
from tradeplans.services import native
from tradeplans.services.windows import (
    _account, _grant, _handle, con, pywintypes, scm, security,
)


def _require_admin():
    import ctypes
    if not ctypes.windll.shell32.IsUserAnAdmin():
        raise PermissionError("Run MCP provisioning or deprovisioning from an elevated shell")


def _status(name, service):
    raw = scm.QueryServiceStatusEx(service)
    states = {
        scm.SERVICE_STOPPED: "STOPPED", scm.SERVICE_START_PENDING: "START_PENDING",
        scm.SERVICE_STOP_PENDING: "STOP_PENDING", scm.SERVICE_RUNNING: "RUNNING",
        scm.SERVICE_PAUSED: "PAUSED", scm.SERVICE_PAUSE_PENDING: "PAUSE_PENDING",
        scm.SERVICE_CONTINUE_PENDING: "CONTINUE_PENDING",
    }
    return {"service_name": name, "state": states.get(raw["CurrentState"], "UNKNOWN"),
            "pid": raw["ProcessId"] or None, "win32_exit_code": raw["Win32ExitCode"],
            "service_exit_code": raw["ServiceSpecificExitCode"]}


def _wait(name, service, desired, pending, timeout=60):
    deadline = time.monotonic() + timeout
    while True:
        result = _status(name, service)
        if result["state"] == desired:
            return result
        if result["state"] != pending:
            raise ValueError(f"MCP service reached {result['state']} while waiting for {desired}"
                             f" (Windows exit code {result['win32_exit_code']})")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"MCP service did not reach {desired}; inspect MCP status")
        time.sleep(0.25)


def _start(name, service):
    result = _status(name, service)
    if result["state"] == "RUNNING":
        return result
    if result["state"] == "STOPPED":
        scm.StartService(service, [])
    elif result["state"] != "START_PENDING":
        raise ValueError(f"Cannot start MCP service in {result['state']}")
    return _wait(name, service, "RUNNING", "START_PENDING")


def _stop(name, service):
    result = _status(name, service)
    if result["state"] == "STOPPED":
        return result
    if result["state"] == "RUNNING":
        scm.ControlService(service, scm.SERVICE_CONTROL_STOP)
    elif result["state"] != "STOP_PENDING":
        raise ValueError(f"Cannot stop MCP service in {result['state']}")
    return _wait(name, service, "STOPPED", "STOP_PENDING")


def _provision(name, account, operator, port, allow_live, manual_start):
    _require_admin()
    if not account:
        raise ValueError("Specify the existing non-admin Windows MCP runtime account")
    runtime, username = _account(account)
    controller, _ = _account(operator or account)
    owner = security.ConvertSidToStringSid(runtime)
    payload = service_config.encode(owner, port, allow_live)
    image = service_config.image(name, payload)
    if not sys.stdin.isatty():
        raise ValueError("Provisioning requires an interactive terminal")
    password = getpass(f"Windows service password for {username}: ")
    if not password:
        raise ValueError("Empty service password")
    domain, user = username.split("\\", 1)
    security.LogonUser(user, domain, password, con.LOGON32_LOGON_SERVICE,
                       con.LOGON32_PROVIDER_DEFAULT).Close()
    access = scm.SC_MANAGER_CONNECT | scm.SC_MANAGER_CREATE_SERVICE
    rights = scm.SERVICE_QUERY_STATUS | con.READ_CONTROL | con.WRITE_DAC | con.DELETE
    start_type = scm.SERVICE_DEMAND_START if manual_start else scm.SERVICE_AUTO_START
    with _handle(scm.OpenSCManager(None, None, access)) as manager:
        with _handle(scm.CreateService(
            manager, name, "TradePlans MCP (" + name.removeprefix("tradeplans-mcp-") + ")",
            rights, scm.SERVICE_WIN32_OWN_PROCESS, start_type, scm.SERVICE_ERROR_NORMAL,
            image, None, False, None, username, password,
        )) as service:
            try:
                _grant(service, controller)
            except Exception:
                # This handle is exclusively to the service we just created.
                scm.DeleteService(service)
                raise
            return _status(name, service)


def _deprovision(name, service):
    result = _status(name, service)
    if result["state"] != "STOPPED":
        raise ValueError("Stop the MCP service before deprovisioning")
    config = scm.QueryServiceConfig(service)
    payload = config[3].rsplit(" ", 1)[-1]
    owner, settings, _, _ = service_config.decode(payload)
    account = security.LookupAccountName(None, config[7].removeprefix(".\\"))[0]
    if (config[0] != scm.SERVICE_WIN32_OWN_PROCESS
            or config[1] not in (scm.SERVICE_AUTO_START, scm.SERVICE_DEMAND_START)
            or owner != security.ConvertSidToStringSid(account)
            or settings != native.service_settings()
            or config[3] != service_config.image(name, payload)):
        raise ValueError("Unexpected MCP service command or account; inspect manually using the original installation")
    scm.DeleteService(service)
    return {"service_name": name, "state": "NOT_INSTALLED", "pid": None}


def manage(action, *, account=None, operator=None, port=8000, allow_live=False, manual_start=False):
    name = service_config.service_name()
    if action == "provision":
        return _provision(name, account, operator, port, allow_live, manual_start)
    rights = scm.SERVICE_QUERY_STATUS
    if action == "deprovision":
        _require_admin()
        rights |= scm.SERVICE_QUERY_CONFIG | con.DELETE
    elif action in ("start", "restart"):
        rights |= scm.SERVICE_START
        if action == "restart":
            rights |= scm.SERVICE_STOP
    elif action == "stop":
        rights |= scm.SERVICE_STOP
    elif action != "status":
        raise ValueError("Unknown MCP service operation")
    with _handle(scm.OpenSCManager(None, None, scm.SC_MANAGER_CONNECT)) as manager:
        try:
            handle = scm.OpenService(manager, name, rights)
        except pywintypes.error as exc:
            if exc.winerror == 1060 and action == "status":
                return {"service_name": name, "state": "NOT_INSTALLED", "pid": None}
            raise
        with _handle(handle) as service:
            if action == "status":
                return _status(name, service)
            if action == "deprovision":
                return _deprovision(name, service)
            if action in ("stop", "restart"):
                result = _stop(name, service)
                if action == "stop":
                    return result
            return _start(name, service)
