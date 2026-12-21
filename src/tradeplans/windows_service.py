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
    # QueryServiceStatusEx and ControlService are separate SCM calls. The
    # service can enter a pending state or exit between them.
    deadline = time.monotonic() + 60
    first = True
    requested = False
    while True:
        result = _status(name, service)
        state = result["state"]
        if state == "STOPPED":
            if not first and (result["win32_exit_code"] or result["service_exit_code"]):
                raise ValueError(f"Service stopped with error {result['win32_exit_code']}"
                                 f"/{result['service_exit_code']}; inspect status before restarting")
            return result
        first = False
        if state not in ("RUNNING", "START_PENDING", "STOP_PENDING"):
            raise ValueError(f"Cannot stop service in {state}")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Service did not reach STOPPED; last state: {state}")
        if state == "RUNNING" and not requested:
            try:
                scm.ControlService(service, scm.SERVICE_CONTROL_STOP)
            except pywintypes.error as exc:
                if exc.winerror not in (1061, 1062):  # transition or already stopped
                    raise
            else:
                requested = True
        # Re-query after a transient refusal or accepted stop, and wait for
        # actual STOPPED. Never treat the error alone as successful shutdown.
        time.sleep(0.25)


def provision(name, display_name, image_for_owner, *, account, operator=None,
              manual_start=False, restricted=False, dependencies=()):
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
            start_type, scm.SERVICE_ERROR_NORMAL, image, None, False, list(dependencies) or None, username, password,
        )) as service:
            try:
                _grant(service, controller)
            except Exception:
                scm.DeleteService(service)
                raise
            return _status(name, service)


def query_definition(name):
    """Read SCM configuration, not runtime credentials."""
    with _handle(scm.OpenSCManager(None, None, scm.SC_MANAGER_CONNECT)) as manager:
        with _handle(scm.OpenService(manager, name, scm.SERVICE_QUERY_CONFIG)) as service:
            return scm.QueryServiceConfig(service)


def verify_runtime(owner, *, restricted=False):
    token = security.OpenProcessToken(win32api.GetCurrentProcess(), con.TOKEN_QUERY)
    try:
        sid = security.GetTokenInformation(token, security.TokenUser)[0]
        if restricted:
            groups = security.GetTokenInformation(token, security.TokenGroups)
            if any(security.ConvertSidToStringSid(group) == "S-1-5-32-544" for group, _ in groups):
                raise PermissionError("Service runtime account must not belong to local Administrators")
        if security.ConvertSidToStringSid(sid) != owner:
            raise PermissionError("Service runtime account differs from provisioning")
    finally:
        token.Close()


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


def host(name, run, stop, *, ready_after_start=False):
    """Minimal SCM host. A stop control requests cooperative service shutdown."""
    import ctypes as c
    from ctypes.wintypes import DWORD, HANDLE, LPWSTR

    api = c.WinDLL("advapi32", use_last_error=True)
    main_type = c.WINFUNCTYPE(None, DWORD, c.POINTER(LPWSTR))
    handler_type = c.WINFUNCTYPE(None, DWORD)

    class Entry(c.Structure):
        _fields_ = [("name", LPWSTR), ("main", main_type)]

    class Status(c.Structure):
        _fields_ = [(k, DWORD) for k in ("type", "state", "controls", "error",
                                        "specific", "progress", "wait")]

    register = api.RegisterServiceCtrlHandlerW
    register.restype = HANDLE
    register.argtypes = [LPWSTR, handler_type]
    api.SetServiceStatus.argtypes = [HANDLE, c.POINTER(Status)]
    api.StartServiceCtrlDispatcherW.argtypes = [c.POINTER(Entry)]
    handle = None
    current_state = 2

    def report(state, error=0):
        nonlocal current_state
        status = Status(16, state, 5 if state == 4 else 0, error, 0,
                        int(state in (2, 3)), 60000 if state in (2, 3) else 0)
        if not api.SetServiceStatus(handle, c.byref(status)):
            raise c.WinError(c.get_last_error())
        current_state = state

    @handler_type
    def control(code):
        if code in (1, 5):
            try:
                report(3)
            finally:
                stop.set()
        elif code == 4:
            report(current_state)

    @main_type
    def service_main(argc, argv):
        nonlocal handle
        handle = register(name, control)
        if not handle:
            return
        report(2 if ready_after_start else 4)
        try:
            if ready_after_start:
                run(lambda: report(4) if not stop.is_set() else None)
            else:
                run()
        except Exception:
            report(1, 1064)
        else:
            report(1)

    table = (Entry * 2)(Entry(name, service_main), Entry())
    if not api.StartServiceCtrlDispatcherW(table):
        raise c.WinError(c.get_last_error())

def verify_key_acl(path, owner):
    """Reject a secret file with a broad allow ACL; never open/read its content."""
    descriptor = security.GetNamedSecurityInfo(
        str(path), security.SE_FILE_OBJECT,
        security.OWNER_SECURITY_INFORMATION | security.DACL_SECURITY_INFORMATION)
    allowed = {owner, "S-1-5-18", "S-1-5-32-544"}  # runtime user, SYSTEM, Administrators
    acl = descriptor.GetSecurityDescriptorDacl()
    file_owner = descriptor.GetSecurityDescriptorOwner()
    if (acl is None or file_owner is None
            or security.ConvertSidToStringSid(file_owner) not in allowed):
        raise PermissionError("Restrict runtime key file ownership and ACL before provisioning")
    for index in range(acl.GetAceCount()):
        ace = acl.GetAce(index)
        # Reject unknown/extended ACE types rather than guessing their meaning.
        if ace[0][0] == security.ACCESS_DENIED_ACE_TYPE:
            continue
        if (ace[0][0] != security.ACCESS_ALLOWED_ACE_TYPE
                or security.ConvertSidToStringSid(ace[2]) not in allowed):
            raise PermissionError("Runtime key ACL must allow only the tunnel user, SYSTEM and Administrators")
