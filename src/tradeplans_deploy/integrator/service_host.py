"""SCM host for the configured release integrator."""
import sys
from threading import Event

from tradeplans_deploy.integrator import config
from .bridge import Bridge


def main():
    if sys.platform != "win32":
        raise RuntimeError("release integrator service hosting requires Windows")
    from tradeplans import windows_service

    owner, path = config.decode(sys.argv[1])
    stop = Event()

    def run(ready):
        windows_service.verify_runtime(owner, restricted=True)
        Bridge(*path).serve(stop, ready)

    windows_service.host(config.SERVICE_NAME, run, stop, ready_after_start=True)


if __name__ == "__main__":
    main()
