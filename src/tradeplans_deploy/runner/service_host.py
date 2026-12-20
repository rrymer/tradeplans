"""SCM host for the configured GitHub runner."""
import sys
from pathlib import Path
from threading import Event

from tradeplans_deploy.runner import config
from tradeplans_deploy.process import run_process


def run_runner(path, stop, ready):
    import win32api
    path = config.runner_directory(str(path))
    cmd = Path(win32api.GetSystemDirectory()) / "cmd.exe"
    run_process(cmd, ["/d", "/s", "/c", "run.cmd"], path, stop, ready)


def main():
    if sys.platform != "win32":
        raise RuntimeError("GitHub runner service hosting requires Windows")
    from tradeplans import windows_service

    owner, path = config.decode(sys.argv[1])
    stop = Event()

    def run(ready):
        windows_service.verify_runtime(owner, restricted=True)
        run_runner(path, stop, ready)

    windows_service.host(config.SERVICE_NAME, run, stop, ready_after_start=True)


if __name__ == "__main__":
    main()
