"""Fixed UAT locations pinned at service provisioning."""
import base64
import json
import os
import subprocess
import sys
import sysconfig

from .bridge import Bridge, ENV

SERVICE_NAME = "tradeplans-uat-integrator"


def integrator_directory():
    bridge = Bridge(os.environ.get("TRADEPLANS_ENV_DIR", ""), os.environ.get(ENV, ""))
    return [str(bridge.home), str(bridge.private)]


def encode(owner, paths):
    return base64.urlsafe_b64encode(json.dumps([owner, paths]).encode()).decode()


def decode(payload):
    owner, paths = json.loads(base64.b64decode(payload, altchars=b"-_", validate=True))
    if not isinstance(owner, str) or not owner or not isinstance(paths, list) or len(paths) != 2:
        raise ValueError("Invalid integration configuration")
    return owner, paths


def image(payload):
    bootstrap = ("import runpy,site,sys;site.addsitedir(sys.argv.pop(1));"
                 "runpy.run_module('tradeplans_deploy.integrator.service_host',run_name='__main__')")
    return subprocess.list2cmdline([sys._base_executable, "-I", "-S", "-c",
                                   bootstrap, sysconfig.get_path("purelib"), payload])
