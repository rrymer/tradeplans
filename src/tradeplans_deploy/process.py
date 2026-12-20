"""Windows child process containment and cooperative shutdown."""
from contextlib import contextmanager
import ctypes
import subprocess
import time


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


def run_process(executable, args, cwd, stop, ready, *, probe=None, environment=None):
    """Supervise an executable and its descendants; gate SCM readiness on an optional probe."""
    import win32con as con
    import win32event
    import win32job
    import win32process
    command = subprocess.list2cmdline([str(executable), *args])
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
            # spawning before the parent process is contained.
            process, thread, pid, _ = win32process.CreateProcess(
                str(executable), command, None, None, False,
                con.CREATE_SUSPENDED | con.CREATE_NEW_PROCESS_GROUP,
                environment, str(cwd), win32process.STARTUPINFO(),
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
            announced = False
            deadline = time.monotonic() + 35 if probe is not None else None
            if probe is None:
                ready()
                announced = True
            while not stop.is_set():
                if win32event.WaitForSingleObject(process, 250) == win32event.WAIT_OBJECT_0:
                    raise RuntimeError(f"Child process exited unexpectedly ({win32process.GetExitCodeProcess(process)})")
                if not announced:
                    if probe():
                        ready()
                        announced = True
                    elif time.monotonic() >= deadline:
                        raise TimeoutError("Child readiness timed out")
            # Request graceful shutdown via Ctrl-Break. A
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
                    raise TimeoutError("Child did not exit after shutdown request")
                time.sleep(0.25)
        finally:
            # KILL_ON_JOB_CLOSE removes remaining descendants if graceful
            # shutdown failed or the wrapper encountered an error.
            job.Close()
            if thread is not None:
                thread.Close()
            if process is not None:
                process.Close()
