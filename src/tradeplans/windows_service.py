"""Shared, local Windows service lifecycle helpers, independent of trading state."""

from contextlib import contextmanager
from getpass import getpass
import sys
import time

import pywintypes
import win32api
import win32con as con
import win32security as security
import win32service as scm


@contextmanager
def _handle(handle):
    try:
        yield handle
    finally:
        scm.CloseServiceHandle(handle)


def _require_admin():
    import ctypes
    if not ctypes.windll.shell32.IsUserAnAdmin():
        raise PermissionError("Run service provisioning or deprovisioning from an elevated shell")


def _account(value):
    if value:
        sid = security.LookupAccountName(None, value)[0]
    else:
        token = security.OpenProcessToken(win32api.GetCurrentProcess(), con.TOKEN_QUERY)
        try:
            sid = security.GetTokenInformation(token, security.TokenUser)[0]
        finally:
            token.Close()
    user, domain, kind = security.LookupAccountSid(None, sid)
    if kind != security.SidTypeUser:
        raise ValueError("Specify a Windows user account")
    return sid, domain + "\\" + user


def _grant(service, sid):
    """Grant only status/start/stop, preserving the existing service DACL."""
    flag = security.DACL_SECURITY_INFORMATION
    descriptor = scm.QueryServiceObjectSecurity(service, flag)
    acl = descriptor.GetSecurityDescriptorDacl()
    if acl is None:
        raise ValueError("Refusing to modify a service without a DACL")
    mask = scm.SERVICE_START | scm.SERVICE_STOP | scm.SERVICE_QUERY_STATUS
    for index in range(acl.GetAceCount()):
        ace = acl.GetAce(index)
        if ace[0][0] == security.ACCESS_ALLOWED_ACE_TYPE and ace[2] == sid:
            mask &= ~ace[1]
    if mask:
        acl.AddAccessAllowedAce(security.ACL_REVISION, mask, sid)
        descriptor.SetSecurityDescriptorDacl(True, acl, False)
        scm.SetServiceObjectSecurity(service, flag, descriptor)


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
            raise ValueError(f"Service reached {result['state']} while waiting for {desired}"
                             f" (Windows exit code {result['win32_exit_code']})")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Service did not reach {desired}; inspect service status")
        time.sleep(0.25)


def _start(name, service):
    result = _status(name, service)
    if result["state"] == "RUNNING":
        return result
    if result["state"] == "STOPPED":
        scm.StartService(service, [])
    elif result["state"] != "START_PENDING":
        raise ValueError(f"Cannot start service in {result['state']}")
    return _wait(name, service, "RUNNING", "START_PENDING")


def _stop(name, service):
    result = _status(name, service)
    if result["state"] == "STOPPED":
        return result
    if result["state"] == "RUNNING":
        scm.ControlService(service, scm.SERVICE_CONTROL_STOP)
    elif result["state"] != "STOP_PENDING":
        raise ValueError(f"Cannot stop service in {result['state']}")
    result = _wait(name, service, "STOPPED", "STOP_PENDING")
    if result["win32_exit_code"] or result["service_exit_code"]:
        raise ValueError(f"Service stopped with error {result['win32_exit_code']}"
                         f"/{result['service_exit_code']}; inspect status before restarting")
    return result


def provision(name, display_name, image_for_owner, *, account, operator=None,
              manual_start=False, restricted=False):
    """Create a stopped service under an explicit user, never LocalSystem."""
    _require_admin()
    if not account:
        raise ValueError("Specify the non-admin Windows service runtime account")
    runtime, username = _account(account)
    controller, _ = _account(operator if restricted else operator or account)
    if restricted and runtime == controller:
        raise ValueError("The runner account and its service manager must be different users")
    owner = security.ConvertSidToStringSid(runtime)
    image = image_for_owner(owner)
    if not sys.stdin.isatty():
        raise ValueError("Provisioning requires an interactive terminal")
    password = getpass(f"Windows service password for {username}: ")
    if not password:
        raise ValueError("Empty service password")
    domain, user = username.split("\\", 1)
    token = security.LogonUser(user, domain, password, con.LOGON32_LOGON_SERVICE,
                               con.LOGON32_PROVIDER_DEFAULT)
    try:
        if restricted:
            groups = security.GetTokenInformation(token, security.TokenGroups)
            if any(security.ConvertSidToStringSid(sid) == "S-1-5-32-544" for sid, _ in groups):
                raise ValueError("The GitHub runner must not belong to local Administrators")
    finally:
        token.Close()
    access = scm.SC_MANAGER_CONNECT | scm.SC_MANAGER_CREATE_SERVICE
    rights = scm.SERVICE_QUERY_STATUS | con.READ_CONTROL | con.WRITE_DAC | con.DELETE
    start_type = scm.SERVICE_DEMAND_START if manual_start else scm.SERVICE_AUTO_START
    with _handle(scm.OpenSCManager(None, None, access)) as manager:
        with _handle(scm.CreateService(
            manager, name, display_name, rights, scm.SERVICE_WIN32_OWN_PROCESS,
            start_type, scm.SERVICE_ERROR_NORMAL, image, None, False, None, username, password,
        )) as service:
            try:
                _grant(service, controller)
            except Exception:
                scm.DeleteService(service)
                raise
            return _status(name, service)


def manage(name, action, validate_definition):
    """Operate on a named service using only the rights needed for the action."""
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
        raise ValueError("Unknown service operation")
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
                result = _status(name, service)
                if result["state"] != "STOPPED":
                    raise ValueError("Stop the service before deprovisioning")
                validate_definition(scm.QueryServiceConfig(service))
                scm.DeleteService(service)
                return {"service_name": name, "state": "NOT_INSTALLED", "pid": None}
            if action in ("stop", "restart"):
                result = _stop(name, service)
                if action == "stop":
                    return result
            return _start(name, service)


def verify_owner(config, owner):
    account = security.LookupAccountName(None, config[7].removeprefix(".\\"))[0]
    if (config[0] != scm.SERVICE_WIN32_OWN_PROCESS
            or config[1] not in (scm.SERVICE_AUTO_START, scm.SERVICE_DEMAND_START)
            or owner != security.ConvertSidToStringSid(account)):
        raise ValueError("Unexpected service type, startup mode or runtime account; inspect manually")
