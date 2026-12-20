"""SCM host for run.cmd, with a private console and owned process tree."""

from contextlib import contextmanager
import ctypes
import subprocess
import sys
from threading import Event
import time

from tradeplans.deploy import config
from tradeplans.service_host import _windows


@contextmanager
def _console():
    # A service normally has no console. Its child process group must share
    # a console with this wrapper in order to receive a targeted Ctrl-Break.
    from ctypes.wintypes import BOOL, DWORD
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GenerateConsoleCtrlEvent.argtypes = [DWORD, DWORD]
    kernel.GenerateConsoleCtrlEvent.restype = BOOL
    allocated = not kernel.GetConsoleCP()
    if allocated and not kernel.AllocConsole():
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield kernel
    finally:
        if allocated:
            kernel.FreeConsole()


def run_runner(path, stop, ready):
    """Keep run.cmd in a kill-on-close job; request shutdown before cleanup."""
    import win32api
    import win32con as con
    import win32event
    import win32job
    import win32process
    from pathlib import Path

    path = config.runner_directory(str(path))
    cmd = str(Path(win32api.GetSystemDirectory()) / "cmd.exe")
    # No user-controlled shell interpolation; cwd is the validated directory.
    command = subprocess.list2cmdline([cmd, "/d", "/s", "/c", "run.cmd"])
    if stop.is_set():
        return
    with _console() as kernel:
        job = win32job.CreateJobObject(None, "")
        process = thread = None
        try:
            limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
            limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
            # Suspend before assignment so no child can escape the job by
            # spawning before the runner's cmd.exe is contained.
            process, thread, pid, _ = win32process.CreateProcess(
                cmd, command, None, None, False,
                con.CREATE_SUSPENDED | con.CREATE_NEW_PROCESS_GROUP,
                None, str(path), win32process.STARTUPINFO(),
            )
            try:
                win32job.AssignProcessToJobObject(job, process)
            except Exception:
                # The suspended process has not joined the job; terminate it.
                win32process.TerminateProcess(process, 1)
                raise
            win32process.ResumeThread(thread)
            thread.Close()
            thread = None
            ready()
            while not stop.is_set():
                if win32event.WaitForSingleObject(process, 250) == win32event.WAIT_OBJECT_0:
                    raise RuntimeError(f"GitHub runner exited unexpectedly ({win32process.GetExitCodeProcess(process)})")
            # Runner.Listener handles Ctrl-Break as a shutdown request. A
            # bounded wait prevents leaving the service permanently pending.
            def active():
                return win32job.QueryInformationJobObject(
                    job, win32job.JobObjectBasicAccountingInformation
                )["ActiveProcesses"]

            if not active():
                return
            if not kernel.GenerateConsoleCtrlEvent(1, pid) and active():
                raise ctypes.WinError(ctypes.get_last_error())
            deadline = time.monotonic() + 45
            while True:
                if not active():
                    return
                if time.monotonic() >= deadline:
                    raise TimeoutError("Runner did not exit after shutdown request")
                time.sleep(0.25)
        finally:
            # KILL_ON_JOB_CLOSE removes remaining descendants if graceful
            # shutdown failed or the wrapper encountered an error.
            job.Close()
            if thread is not None:
                thread.Close()
            if process is not None:
                process.Close()


def main():
    if sys.platform != "win32":
        raise RuntimeError("GitHub runner service hosting requires Windows")
    import win32api
    import win32con
    import win32security

    owner, path = config.decode(sys.argv[1])
    stop = Event()

    def run(ready):
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
            groups = win32security.GetTokenInformation(token, win32security.TokenGroups)
            if any(win32security.ConvertSidToStringSid(group) == "S-1-5-32-544" for group, _ in groups):
                raise PermissionError("Runner service account must not belong to local Administrators")
        finally:
            token.Close()
        if win32security.ConvertSidToStringSid(sid) != owner:
            raise PermissionError("Runner service account differs from provisioning")
        run_runner(path, stop, ready)

    _windows(config.SERVICE_NAME, run, stop, ready_after_start=True)


if __name__ == "__main__":
    main()
