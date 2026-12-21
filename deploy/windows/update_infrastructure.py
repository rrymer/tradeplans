"""Local, elevated update of the existing UAT infrastructure venv only."""
import argparse
from contextlib import closing
from importlib import import_module
from importlib.metadata import version
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import sysconfig
from zipfile import ZipFile

KEYS = {"TRADEPLANS_ENV_DIR", "TRADEPLANS_CONFIG_PATH", "TRADEPLANS_DB_PATH",
        "TRADEPLANS_STRATEGY_CURRENT", "TRADEPLANS_DEPLOYMENT_DIR",
        "SCHWAB_REDIRECT_URI", "SCHWAB_KEYCHAIN_ACCOUNT"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def configure(path):
    # Apply the exact allowlist before importing any environment-bound package.
    settings = json.loads(path.read_text(encoding="utf-8-sig"))
    require(isinstance(settings, dict) and settings.keys() == KEYS and
            all(isinstance(v, str) and v.strip() and not any(c in v for c in "\r\n\0")
                for v in settings.values()), "Invalid or incomplete infrastructure settings")
    for key in KEYS:
        if key.startswith("TRADEPLANS_"):
            require(Path(settings[key]).is_absolute(), f"Expected absolute path for {key}")
    os.environ.update(settings)
    return settings


def service(component, action):
    return import_module(f"tradeplans_deploy.{component}.windows").manage(action)


def inventory(settings):
    from tradeplans import windows_service as scm
    from tradeplans_deploy.mcp import service_config, windows
    from tradeplans_deploy.tunnel import config as tunnel
    from tradeplans_deploy.integrator import config as integrator
    from tradeplans_deploy.runner import config as runner

    name = service_config.service_name()
    require(settings == service_config.settings_for_mcp(), "Unexpected effective MCP settings")
    port = windows.verify_definition(name, scm.query_definition(name))
    components = ["integrator", "mcp", "tunnel"]
    for component, module, target in (
        ("tunnel", tunnel, tunnel.service_name(name)),
        ("integrator", integrator, integrator.SERVICE_NAME),
        ("runner", runner, runner.SERVICE_NAME),
    ):
        if component == "runner" and service(component, "status")["state"] == "NOT_INSTALLED":
            continue
        definition = scm.query_definition(target)
        payload = definition[3].rsplit(" ", 1)[-1]
        if component == "runner" and definition[3] != module.image(payload):
            # Bootstrap commonly keeps the delivery runner in a separate venv.
            require(os.path.normcase(sys.prefix) not in os.path.normcase(definition[3]),
                    "Unrecognized shared runner definition")
            continue
        owner, *args = module.decode(payload)
        scm.verify_owner(definition, owner)
        require(definition[3] == module.image(payload), f"Unexpected {component} installation")
        if component == "tunnel":
            require(args[:2] == [name, port] and list(definition[6] or []) == [name],
                    "Unexpected tunnel dependency")
        elif component == "integrator":
            require(args[0] == integrator.integrator_directory(), "Integrator targets another environment")
        else:
            components.insert(0, "runner")

    states = {c: service(c, "status")["state"] for c in components}
    require(set(states.values()) <= {"STOPPED", "RUNNING"}, "Missing or transitioning service")
    require(states["tunnel"] != "RUNNING" or states["mcp"] == "RUNNING", "Inconsistent tunnel state")
    return states


def check_idle():
    from tradeplans_deploy import activation
    from tradeplans_deploy.integrator.bridge import Bridge, ENV
    bridge = Bridge(os.environ["TRADEPLANS_ENV_DIR"], os.environ[ENV])
    require(bridge.db == Path(os.environ["TRADEPLANS_DB_PATH"]) and
            bridge.pointer == Path(os.environ["TRADEPLANS_STRATEGY_CURRENT"]),
            "Wrong database or strategy selector")
    require(activation.snapshot_services(bridge.db, bridge.pointer, sys._base_executable),
            "Strategy workers must be stopped")
    with closing(sqlite3.connect(bridge.queue.as_uri() + "?mode=ro", uri=True)) as db:
        require(not db.execute("SELECT 1 FROM requests WHERE state IN ('QUEUED','CLAIMED')").fetchone(),
                "Release operation pending")


def stage(source, digest, directory):
    from tradeplans_deploy.integrator import wheel
    directory.mkdir()
    target = directory / source.name
    wheel.copy_verified(source, target, digest.lower())
    files = wheel.generate(target)
    require("tradeplans_deploy/mcp/server.py" in files, "Missing MCP server")
    return target


def verify_pair(candidate, previous):
    from tradeplans_deploy import activation
    from tradeplans_deploy.integrator import wheel

    packages = Path(sysconfig.get_path("purelib"))
    with ZipFile(previous) as old, ZipFile(candidate) as new:
        for name in wheel.generate(previous):
            require(old.read(name) == (packages / name).read_bytes(),
                    "Rollback wheel does not match installed code")
        schema = activation.SCHEMA.as_posix()
        require(old.read(schema) == new.read(schema), "Schema change requires separate maintenance")
        module = candidate.parent / activation.DATABASE_MODULE
        module.parent.mkdir(parents=True)
        module.write_bytes(new.read(activation.DATABASE_MODULE.as_posix()))
        require(activation.schema_version(candidate.parent) == activation.schema_version(packages),
                "Schema version change requires separate maintenance")


def install(uv, wheel, scratch):
    from tradeplans_deploy.activation import clean_environment
    command = [str(uv), "--no-config", "--offline", "--no-cache", "pip"]
    options = dict(check=True, cwd=scratch, env=clean_environment(scratch))
    subprocess.run(command + ["install", "--python", sys.executable, "--no-index",
                               "--no-deps", "--reinstall", "--link-mode", "copy", str(wheel)], **options)
    subprocess.run(command + ["check", "--python", sys.executable], **options)
    # Fresh interpreter. This process still has the original management modules.
    subprocess.run([sys.executable, "-I", "-c",
                    "from importlib.metadata import version; import sys; "
                    "from tradeplans_deploy.mcp import server; "
                    "from tradeplans_deploy.integrator import service_host; "
                    "from tradeplans_deploy.tunnel import service_host; "
                    "sys.exit(version('tradeplans') != sys.argv[1])", wheel.name.split("-")[1]],
                   check=True, cwd=scratch)


def update(states, replace, restore):
    running = [c for c, state in states.items() if state == "RUNNING"]

    def stop():
        for component in reversed(running):
            service(component, "stop")

    def start():
        for component in running:
            service(component, "start")
        for component, expected in states.items():
            require(service(component, "status")["state"] == expected,
                    f"Unexpected final {component} state")

    changed = False
    try:
        stop()
        check_idle()
        changed = True
        replace()
        start()
    except (Exception, KeyboardInterrupt):
        if changed:
            print("Update failed. Restoring the previous wheel.", file=sys.stderr)
            stop()
            restore()
        start()
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--uv", required=True, type=Path)
    parser.add_argument("--wheel", required=True, type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--previous", required=True, type=Path)
    parser.add_argument("--previous-sha256", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    require(sys.platform == "win32" and sys.flags.isolated and sys.prefix != sys.base_prefix,
            "Use the pinned Windows venv's python.exe -I")
    import ctypes
    require(ctypes.windll.shell32.IsUserAnAdmin(), "Run from an elevated terminal")
    settings = configure(args.config)
    from tradeplans.locks import file_lock
    from tradeplans_deploy import delivery
    from tradeplans.services import pool

    uv = delivery.safe_path(args.uv)
    require(uv.is_file() and uv.name.lower() == "uv.exe", "Expected trusted uv.exe")
    root = delivery.safe_path(Path(sys.prefix))
    require(args.previous.name == f"tradeplans-{version('tradeplans')}-py3-none-any.whl",
            "Previous wheel must match the installed version")
    with file_lock(root / ".infrastructure.lock"), tempfile.TemporaryDirectory() as tmp:
        scratch = Path(tmp)
        candidate = stage(args.wheel, args.sha256, scratch / "new")
        previous = stage(args.previous, args.previous_sha256, scratch / "previous")
        verify_pair(candidate, previous)
        states = inventory(settings)
        check_idle()
        print(root, states, previous.name, "->", candidate.name)
        if not args.apply:
            print("Preflight only. Pass --apply to install.")
            return
        with pool.lock():
            update(states, lambda: install(uv, candidate, scratch),
                   lambda: install(uv, previous, scratch))
        print("Infrastructure updated. Prior service states restored.")


if __name__ == "__main__":
    main()
