"""Validate and pin local OpenAI tunnel configuration; never load the secret value."""
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import sysconfig

import yaml

from tradeplans_deploy import loopback_tls


EXE_ENV = "TRADEPLANS_TUNNEL_EXE"
LOG_LEVELS = ("debug", "info", "warn")


def local_file(value, description):
    if not value or not Path(value).is_absolute():
        raise ValueError(f"Specify an absolute local {description} path")
    path = Path(value).resolve(strict=True)
    if path.drive.startswith("\\") or not path.is_file():
        raise ValueError(f"Expected a local {description} file")
    return path


def executable_path(value=None):
    path = local_file(value or os.environ.get(EXE_ENV), "tunnel-client executable")
    if path.name.lower() != "tunnel-client.exe":
        raise ValueError("Expected tunnel-client.exe")
    return path


def service_name(mcp_name):
    if not re.fullmatch(r"tradeplans-mcp-[a-f0-9]{24}", mcp_name):
        raise ValueError("Invalid MCP service name")
    return mcp_name.replace("tradeplans-mcp-", "tradeplans-tunnel-", 1)


def validate_profile(path, mcp_port):
    """Accept a single loopback HTTPS channel and an absolute file reference to the key."""
    path = local_file(path, "tunnel profile")
    try:
        profile = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
        control = profile["control_plane"]
        key_ref = control["api_key"]
        health = profile["health"]["listen_addr"]
        bindings = profile["mcp"]["server_urls"]
        expected = f"https://127.0.0.1:{mcp_port}/mcp"
        if (not isinstance(key_ref, str) or not key_ref.startswith("file:")
                or control.get("base_url") != "https://api.openai.com"
                or not re.fullmatch(r"tunnel_[a-f0-9]{32}", control["tunnel_id"])
                or bindings != [{"channel": "main", "url": expected}]
                or set(profile["mcp"]) != {"server_urls"}
                or set(control) - {"base_url", "url_path", "tunnel_id", "api_key"}
                or profile.get("cloudflared")
                or profile.get("log", {}).get("http_raw_unsafe")):
            raise ValueError
        match = re.fullmatch(r"127\.0\.0\.1:([0-9]+)", health)
        if not match or not 1 <= int(match[1]) <= 65535 or int(match[1]) == mcp_port:
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError, yaml.YAMLError):
        # Do not echo YAML, since a misconfigured profile could contain a literal key.
        raise ValueError("Use the single-channel HTTPS profile with the provisioned MCP URL, "
                         "OpenAI control plane, distinct fixed loopback health port and file: key reference") from None
    key_path = local_file(key_ref[5:], "runtime key")
    return path, int(match[1]), key_path


def encode(owner, mcp_name, mcp_port, executable, profile, health_port, log_level):
    service_name(mcp_name)
    if (not isinstance(owner, str) or not owner or log_level not in LOG_LEVELS
            or any(type(p) is not int or not 1 <= p <= 65535 for p in (mcp_port, health_port))
            or mcp_port == health_port):
        raise ValueError("Invalid tunnel service settings")
    return base64.urlsafe_b64encode(json.dumps(
        [owner, mcp_name, mcp_port, str(executable), str(profile), health_port, log_level]
    ).encode()).decode()


def decode(payload):
    if not re.fullmatch(r"[A-Za-z0-9_=-]+", payload):
        raise ValueError("Invalid tunnel service payload")
    owner, name, port, exe, profile, health, level = json.loads(
        base64.b64decode(payload, altchars=b"-_", validate=True))
    encode(owner, name, port, exe, profile, health, level)
    if not all(isinstance(x, str) and Path(x).is_absolute() for x in (exe, profile)):
        raise ValueError("Invalid tunnel file paths")
    return owner, name, port, Path(exe), Path(profile), health, level


def image(payload):
    bootstrap = ("import runpy,site,sys;site.addsitedir(sys.argv.pop(1));"
                 "runpy.run_module('tradeplans_deploy.tunnel.service_host',run_name='__main__')")
    return subprocess.list2cmdline([sys._base_executable, "-I", "-S", "-c",
                                   bootstrap, sysconfig.get_path("purelib"), payload])


def arguments(profile, health_port, log_level):
    return ["run", "--profile-file", str(profile),
            "--health.listen-addr", f"127.0.0.1:{health_port}",
            "--log.level", log_level, "--log.file", str(profile.with_suffix(".log")),
            "--log.http-raw-unsafe=false", "--admin-ui.enabled=false", *loopback_tls.client_args()]
