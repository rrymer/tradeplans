"""Native worker entry point. Apply the selected environment before importing conf."""
import base64
import json
import os
import signal
import sys
from threading import Event


def _windows(name, run, stop):
    """Minimal SCM host. A stop control requests cooperative journal shutdown."""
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

    def report(state, error=0):
        status = Status(16, state, 5 if state == 4 else 0, error, 0,
                        int(state == 3), 60000 if state == 3 else 0)
        if not api.SetServiceStatus(handle, c.byref(status)):
            raise c.WinError(c.get_last_error())

    @handler_type
    def control(code):
        if code in (1, 5):
            stop.set()
            report(3)
        elif code == 4:
            report(3 if stop.is_set() else 4)

    @main_type
    def service_main(argc, argv):
        nonlocal handle
        handle = register(name, control)
        if not handle:
            return
        report(4)
        try:
            run()
        except Exception:
            report(1, 1064)
        else:
            report(1)

    table = (Entry * 2)(Entry(name, service_main), Entry())
    if not api.StartServiceCtrlDispatcherW(table):
        raise c.WinError(c.get_last_error())


def main():
    operator_sid = None
    if sys.platform == "win32" and len(sys.argv) == 4:
        name, payload, operator_sid = sys.argv[1:]
    else:
        name, payload = sys.argv[1:]
    owner, settings = json.loads(base64.urlsafe_b64decode(payload))
    os.environ.pop("TRADEPLANS_ENV_DIR", None)
    os.environ.update(settings)
    stop = Event()

    def run():
        from tradeplans.services import native
        from tradeplans.services.worker import execute
        if native.identity() != owner:
            raise PermissionError("Service account differs from provisioned identity")
        execute(name, stop, operator_sid=operator_sid)

    if sys.platform == "win32":
        _windows(name, run, stop)
    else:
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
        run()


if __name__ == "__main__":
    main()
