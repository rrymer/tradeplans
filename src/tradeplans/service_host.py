"""Native worker entry point. Apply the selected environment before importing conf."""
import base64
import json
import os
import signal
import sys
from threading import Event


def main():
    operator_sid = None
    if sys.platform == "win32" and len(sys.argv) == 4:
        name, payload, operator_sid = sys.argv[1:]
    else:
        name, payload = sys.argv[1:]
    owner, settings = json.loads(base64.urlsafe_b64decode(payload))
    os.environ.pop("TRADEPLANS_ENV_DIR", None)
    os.environ.pop("TRADEPLANS_STRATEGY_CURRENT", None)
    os.environ.update(settings)
    stop = Event()

    def run():
        from tradeplans.services import native
        from tradeplans.services.worker import execute
        if native.identity() != owner:
            raise PermissionError("Service account differs from provisioned identity")
        execute(name, stop, operator_sid=operator_sid)

    if sys.platform == "win32":
        from tradeplans.windows_service import host
        host(name, run, stop)
    else:
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
        run()


if __name__ == "__main__":
    main()
