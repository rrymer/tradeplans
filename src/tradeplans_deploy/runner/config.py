"""Non-secret configuration for the GitHub runner Windows service."""

import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import sysconfig


SERVICE_NAME = "tradeplans-deploy-runner"
RUNNER_ENV = "TRADEPLANS_RUNNER_DIR"


def runner_directory(value=None):
    if value is None:
        value = os.environ.get(RUNNER_ENV)
    if not value or not Path(value).is_absolute() or "\x00" in value:
        raise ValueError(f"Set {RUNNER_ENV} to the absolute GitHub runner directory")
    path = Path(value).resolve(strict=True)
    if path.drive.startswith("\\"):
        raise ValueError("The GitHub runner directory must be on a local drive")
    if not path.is_dir() or not (path / "run.cmd").is_file():
        raise ValueError(f"{RUNNER_ENV} must contain run.cmd")
    if not (path / ".runner").is_file():
        raise ValueError("Configure the GitHub runner before provisioning the TradePlans service")
    if (path / ".service").exists():
        raise ValueError("Runner is already configured as a GitHub-native service; do not start a second listener")
    return path


def encode(owner, path):
    if not isinstance(owner, str) or not owner:
        raise ValueError("Invalid runner account identity")
    return base64.urlsafe_b64encode(json.dumps([owner, str(path)]).encode()).decode()


def decode(payload):
    if not re.fullmatch(r"[A-Za-z0-9_=-]+", payload):
        raise ValueError("Invalid runner service payload")
    owner, path = json.loads(base64.b64decode(payload, altchars=b"-_", validate=True))
    if (not isinstance(owner, str) or not owner or not isinstance(path, str)
            or not Path(path).is_absolute() or "\x00" in path):
        raise ValueError("Invalid runner service payload")
    return owner, Path(path)


def image(payload):
    # A Windows virtual environment's python.exe launcher can create a
    # redirector child, so run the actual interpreter with its pinned packages.
    bootstrap = ("import runpy,site,sys;site.addsitedir(sys.argv.pop(1));"
                 "runpy.run_module('tradeplans_deploy.runner.service_host',run_name='__main__')")
    return subprocess.list2cmdline([sys._base_executable, "-I", "-S", "-c",
                                   bootstrap, sysconfig.get_path("purelib"), payload])
