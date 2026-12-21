"""Environment-scoped MCP service definitions (no passwords or broker secrets)."""

import base64
from hashlib import sha256
import json
import os
import re
import subprocess
import sys
import sysconfig

from tradeplans.services import native
from tradeplans.store.database import default_db_path


def service_name():
    path = os.path.normcase(str(default_db_path().resolve()))
    return "tradeplans-mcp-" + sha256(path.encode()).hexdigest()[:24]


def validate_port(port):
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("MCP port must be between 1 and 65535")
    return port


def settings_for_mcp():
    settings = dict(native.service_settings())
    if "TRADEPLANS_DEPLOYMENT_DIR" in os.environ:
        settings["TRADEPLANS_DEPLOYMENT_DIR"] = os.environ["TRADEPLANS_DEPLOYMENT_DIR"]
    return settings


def encode(owner, port, allow_live):
    validate_port(port)
    if type(allow_live) is not bool or not isinstance(owner, str) or not owner:
        raise ValueError("Invalid MCP service identity or live setting")
    return base64.urlsafe_b64encode(json.dumps(
        [owner, settings_for_mcp(), port, allow_live]
    ).encode()).decode()


def decode(payload):
    if not re.fullmatch(r"[A-Za-z0-9_=-]+", payload):
        raise ValueError("Invalid MCP service payload")
    owner, settings, port, allow_live = json.loads(
        base64.b64decode(payload, altchars=b"-_", validate=True)
    )
    validate_port(port)
    required = {"TRADEPLANS_CONFIG_PATH", "TRADEPLANS_DB_PATH",
                "SCHWAB_KEYCHAIN_ACCOUNT", "SCHWAB_REDIRECT_URI"}
    if (not isinstance(owner, str) or not owner or type(allow_live) is not bool
            or not isinstance(settings, dict)
            or not required <= settings.keys() <= required | {"TRADEPLANS_ENV_DIR", "TRADEPLANS_STRATEGY_CURRENT", "TRADEPLANS_DEPLOYMENT_DIR"}
            or not all(isinstance(value, str) for value in settings.values())):
        raise ValueError("Invalid MCP service payload")
    return owner, settings, port, allow_live


def image(name, payload):
    # Set the explicit environment before loading TradePlans, including before
    # venv .pth files can import it. Avoid the Windows venv redirector child.
    bootstrap = (
        "import base64,json,os,runpy,site,sys;"
        "packages,name,payload=sys.argv[1:];"
        "settings=json.loads(base64.urlsafe_b64decode(payload))[1];"
        "os.environ.pop('TRADEPLANS_ENV_DIR',None);os.environ.pop('TRADEPLANS_STRATEGY_CURRENT',None);os.environ.update(settings);"
        "site.addsitedir(packages);sys.argv=[sys.argv[0],name,payload];"
        "runpy.run_module('tradeplans_deploy.mcp.service_host',run_name='__main__')"
    )
    return subprocess.list2cmdline([sys._base_executable, "-I", "-S", "-c",
                                   bootstrap, sysconfig.get_path("purelib"), name, payload])


def export_settings(destination):
    """Export the provisioned environment only, never vault values or flags."""
    if sys.platform != "win32":
        raise ValueError("Infrastructure export requires Windows")
    from tradeplans import windows_service
    from pathlib import Path

    windows_service._require_admin()
    name = service_name()
    definition = windows_service.query_definition(name)
    owner, settings, _, _ = decode(definition[3].rsplit(" ", 1)[-1])
    windows_service.verify_owner(definition, owner)
    with Path(destination).open("x", encoding="utf-8") as stream:
        json.dump(settings, stream, indent=2)
        stream.write("\n")
