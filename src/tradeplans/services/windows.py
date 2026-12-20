"""Windows SCM adapter. Administrative functions run only in the CLI."""
from contextlib import contextmanager
from getpass import getpass
import subprocess
import sys

import pywintypes
import win32api
import win32con as con
import win32security as security
import win32service as scm

from . import native, pool


@contextmanager
def _handle(handle):
    try:
        yield handle
    finally:
        scm.CloseServiceHandle(handle)


def inventory(prefix):
    with _handle(scm.OpenSCManager(None, None, scm.SC_MANAGER_ENUMERATE_SERVICE)) as manager:
        states = {scm.SERVICE_STOPPED: "STOPPED", scm.SERVICE_RUNNING: "RUNNING"}
        return {row["ServiceName"]: states.get(row["CurrentState"], "BUSY")
                for row in scm.EnumServicesStatusEx(manager)
                if row["ServiceName"].startswith(prefix) and pool.owns(row["ServiceName"])}


def pid(name):
    with _handle(scm.OpenSCManager(None, None, scm.SC_MANAGER_CONNECT)) as manager:
        with _handle(scm.OpenService(manager, name, scm.SERVICE_QUERY_STATUS)) as service:
            return scm.QueryServiceStatusEx(service)["ProcessId"] or None


def _account(value):
    if value:
        sid = security.LookupAccountName(None, value)[0]
    else:
        sid = security.ConvertStringSidToSid(native.identity())
    user, domain, kind = security.LookupAccountSid(None, sid)
    if kind != security.SidTypeUser:
        raise ValueError("Specify a Windows user account")
    return sid, domain + "\\" + user


def _grant(service, sid):
    """Grant lifecycle and read-only configuration rights, preserving existing ACEs."""
    flag = security.DACL_SECURITY_INFORMATION
    descriptor = scm.QueryServiceObjectSecurity(service, flag)
    acl = descriptor.GetSecurityDescriptorDacl()
    if acl is None:
        raise ValueError("Refusing to modify a service without a DACL")
    mask = scm.SERVICE_START | scm.SERVICE_STOP | scm.SERVICE_QUERY_STATUS | scm.SERVICE_QUERY_CONFIG
    for index in range(acl.GetAceCount()):
        ace = acl.GetAce(index)
        if ace[0][0] == security.ACCESS_ALLOWED_ACE_TYPE and ace[2] == sid:
            mask &= ~ace[1]
    if mask:
        acl.AddAccessAllowedAce(security.ACL_REVISION, mask, sid)
        descriptor.SetSecurityDescriptorDacl(True, acl, False)
        scm.SetServiceObjectSecurity(service, flag, descriptor)


def grant_process_query(operator_sid):
    """Only the SCM worker calls this, and only on its own process."""
    sid = security.ConvertStringSidToSid(operator_sid)
    if security.LookupAccountSid(None, sid)[2] != security.SidTypeUser:
        raise ValueError("Expected an individual operator account")
    process = win32api.GetCurrentProcess()
    kind = security.SE_KERNEL_OBJECT
    flag = security.DACL_SECURITY_INFORMATION
    acl = security.GetSecurityInfo(process, kind, flag).GetSecurityDescriptorDacl()
    if acl is None:
        raise ValueError("Refusing to modify a process without a DACL")
    query = 0x1000  # PROCESS_QUERY_LIMITED_INFORMATION
    for index in range(acl.GetAceCount()):
        ace = acl.GetAce(index)
        if (ace[0][0] == security.ACCESS_ALLOWED_ACE_TYPE and ace[0][1] == 0
                and ace[2] == sid and ace[1] & query):
            return
    acl.AddAccessAllowedAce(security.ACL_REVISION_DS, query, sid)
    security.SetSecurityInfo(process, kind, flag, None, None, acl, None)


def _configured_operator(image, base):
    """Accept the exact legacy command or that command with one user SID."""
    if image == base:
        return None
    if image.startswith(base + " "):
        value = image[len(base) + 1:]
        try:
            sid = security.ConvertStringSidToSid(value)
        except (ValueError, pywintypes.error):
            pass
        else:
            if security.ConvertSidToStringSid(sid) == value:
                return value
    raise ValueError("Unexpected service command; inspect manually")


def _image(name, sid):
    # A Windows venv python.exe may spawn a redirector child. SCM must own
    # the actual worker PID. Use the base interpreter with the pinned venv.
    import sysconfig
    packages = sysconfig.get_path("purelib")
    bootstrap = ("import runpy,site,sys;site.addsitedir(sys.argv.pop(1));"
                 "runpy.run_module('tradeplans.service_host',run_name='__main__')")
    payload = native.command(name, owner=security.ConvertSidToStringSid(sid))[-1]
    from tradeplans.strategy_release import configured_pointer, current_packages, image_prefix
    if pointer := configured_pointer():
        current_packages(pointer)
        return image_prefix(sys._base_executable, pointer, name) + " " + payload
    return subprocess.list2cmdline([sys._base_executable, "-I", "-S", "-c",
                                   bootstrap, packages, name, payload])


def administer(action, count, account, operator):
    """Only elevated CLI calls can open SCM with create rights."""
    import ctypes
    if not ctypes.windll.shell32.IsUserAnAdmin():
        raise PermissionError("Run services maintenance from an elevated shell")
    worker, username = _account(account)
    caller, _ = _account(operator)
    access = scm.SC_MANAGER_CONNECT | scm.SC_MANAGER_CREATE_SERVICE
    password = None
    with pool.lock(), _handle(scm.OpenSCManager(None, None, access)) as manager:
        names = pool.select(action, count)
        for name in names:
            if not pool.owns(name):
                raise ValueError("Invalid slot")
            base = _image(name, worker)
            operator_sid = security.ConvertSidToStringSid(caller)
            image = base + " " + operator_sid
            rights = scm.SERVICE_QUERY_STATUS | scm.SERVICE_QUERY_CONFIG
            rights |= con.DELETE if action == "deprovision" else con.READ_CONTROL | con.WRITE_DAC
            if action == "repair":
                rights |= scm.SERVICE_CHANGE_CONFIG
            try:
                service = scm.OpenService(manager, name, rights)
            except pywintypes.error as exc:
                if exc.winerror != 1060 or action == "deprovision":
                    raise
                if password is None:
                    if not sys.stdin.isatty():
                        raise ValueError("Provisioning requires an interactive terminal")
                    password = getpass(f"Windows service password for {username}: ")
                    if not password:
                        raise ValueError("Empty service password")
                    domain, user = username.split("\\", 1)
                    # Verify service-logon rights and credentials before creating slots.
                    security.LogonUser(user, domain, password, con.LOGON32_LOGON_SERVICE,
                                       con.LOGON32_PROVIDER_DEFAULT).Close()
                service = scm.CreateService(
                    manager, name, name, rights, scm.SERVICE_WIN32_OWN_PROCESS,
                    scm.SERVICE_DEMAND_START, scm.SERVICE_ERROR_NORMAL,
                    image, None, False, None, username, password)
            else:
                if action == "provision":
                    scm.CloseServiceHandle(service)
                    raise ValueError(f"{name} already exists")
            with _handle(service):
                config = scm.QueryServiceConfig(service)
                if (config[0] != scm.SERVICE_WIN32_OWN_PROCESS or config[1] != scm.SERVICE_DEMAND_START
                        or security.LookupAccountName(None, config[7].removeprefix(".\\"))[0] != worker):
                    raise ValueError(f"{name}: service definition or account differs; inspect manually")
                if scm.QueryServiceStatus(service)[1] != scm.SERVICE_STOPPED:
                    raise ValueError(f"{name} is not stopped")
                configured = _configured_operator(config[3], base)
                if action == "deprovision":
                    scm.DeleteService(service)
                elif configured != operator_sid:
                    if action != "repair" or configured is not None:
                        raise ValueError(f"{name}: unexpected operator; inspect manually")
                    unchanged = scm.SERVICE_NO_CHANGE
                    scm.ChangeServiceConfig(service, unchanged, unchanged, unchanged,
                                            image, None, 0, None, None, None, None)
                if action != "deprovision":
                    _grant(service, caller)
            print(action, name)
