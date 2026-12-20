"""Prepare verified, side-by-side UAT candidates without changing active services."""
from __future__ import annotations

import ast
import base64
import json
from importlib.metadata import distributions
import os
from pathlib import Path
import re
import subprocess
import sys

from tradeplans.locks import file_lock, LockBusy
from tradeplans_deploy import delivery


VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:(\.dev|a|b|rc)(\d+))?")
SCHEMA = Path("tradeplans/store/schema/schema.sql")
DATABASE_MODULE = Path("tradeplans/store/database.py")


def version_key(version):
    match = VERSION.fullmatch(version)
    delivery.require(match is not None, "Unsupported package version")
    major, minor, patch, kind, number = match.groups()
    return (int(major), int(minor), int(patch),
            {".dev": 0, "a": 1, "b": 2, "rc": 3, None: 4}[kind], int(number or 0))


def executable(path):
    path = delivery.safe_path(path)
    delivery.require(path.is_file(), "Expected an absolute trusted executable")
    return path


def directory(path):
    path = delivery.safe_path(path)
    delivery.require(path.is_dir(), "Expected an absolute protected directory")
    return path


def clean_environment(scratch):
    # Do not forward GH_TOKEN, Schwab settings, UV/PIP overrides, PYTHONPATH,
    # or the operator's application configuration to installed code.
    keep = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PROCESSOR_ARCHITECTURE",
            "NUMBER_OF_PROCESSORS", "OS", "PATHEXT"}
    env = {key: value for key, value in os.environ.items() if key.upper() in keep}
    env.update({key: str(scratch) for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                                             "TEMP", "TMP", "TRADEPLANS_ENV_DIR")})
    env["SCHWAB_LIVE_TESTS"] = "0"
    return env


def run_command(args, *, cwd, env, timeout):
    # Do not expose subprocess output, private paths, configuration or tokens.
    result = subprocess.run([str(arg) for arg in args], cwd=cwd, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=timeout, check=False, text=True)
    delivery.require(result.returncode == 0, "Candidate installation or validation failed")
    return result.stdout.strip()


def candidate_python(venv):
    return venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def schema_version(packages):
    module = delivery.safe_path(packages / DATABASE_MODULE)
    values = [node.value for node in ast.parse(module.read_text(encoding="utf-8")).body
              if isinstance(node, ast.Assign) and any(
                  isinstance(target, ast.Name) and target.id == "SCHEMA_VERSION" for target in node.targets)]
    delivery.require(len(values) == 1 and isinstance(values[0], ast.Constant)
                     and type(values[0].value) is int, "Cannot determine package schema version")
    return values[0].value


def inspect_candidate(python, root, env, release, active_packages, run):
    # The verified wheel is trusted release code, but its smoke test receives no
    # brokerage or GitHub credentials and runs against a scratch environment.
    output = run([python, "-I", "-c",
                  "import importlib.metadata as m,json,sysconfig;"
                  "print(json.dumps([m.version('tradeplans'),sysconfig.get_path('purelib')]))"],
                 cwd=root, env=env, timeout=30)
    version, packages = json.loads(output)
    delivery.require(version == release.version, "Candidate version does not match release")
    packages = directory(packages)
    delivery.require(packages.is_relative_to(root / "venv"), "Candidate packages escaped the new environment")
    # A changed schema must use separately authorized maintenance. Never open,
    # migrate, or create the actual UAT database during candidate preparation.
    old_schema = delivery.safe_path(active_packages / SCHEMA)
    new_schema = delivery.safe_path(packages / SCHEMA)
    delivery.require(delivery.sha256(old_schema) == delivery.sha256(new_schema)
                     and schema_version(active_packages) == schema_version(packages),
                     "Candidate schema differs; explicit database maintenance required")
    run([python, "-I", "-m", "tradeplans", "--help"], cwd=root, env=env, timeout=30)
    run([python, "-I", "-m", "tradeplans_deploy.cli", "--help"], cwd=root, env=env, timeout=30)
    return packages


def identity(release):
    return {"release_id": release.release_id, "tag": release.tag, "sha": release.sha,
            "run_id": release.run_id, "attempt": release.attempt, "artifact_id": release.artifact_id,
            "artifact_digest": release.artifact_digest, "version": release.version}


def prepare(gh, run_id, attempt, *, releases, active_version, active_packages,
            base_python, uv, run=run_command):
    """Install only into a protected, version-specific candidate directory.

    The runner's inbox is never used as executable input. The separate preparer
    downloads the exact authorized artifact again into its own protected root.
    A partial candidate is deliberately left unready on interruption or failure.
    """
    releases = directory(releases)
    active_packages = directory(active_packages)
    base_python, uv = executable(base_python), executable(uv)
    delivery.require(not releases.is_relative_to(active_packages), "Release root overlaps active packages")
    active = [dist.version for dist in distributions(path=[str(active_packages)])
              if dist.metadata.get("Name", "").lower() == "tradeplans"]
    delivery.require(active == [active_version], "Active package version does not match configured baseline")
    with file_lock(releases / ".prepare.lock"):
        release = delivery.inspect_release(gh.api, run_id, attempt)
        delivery.require(release is not None, "Only authorized UAT prereleases may be prepared")
        delivery.require(version_key(release.version) > version_key(active_version),
                         "Release must be newer than the active version")
        root = releases / release.directory
        delivery.require(not active_packages.is_relative_to(root), "Candidate overlaps active packages")
        ready = root / "ready.json"
        expected = identity(release)
        if root.exists() or root.is_symlink():
            directory(root)
            delivery.require(ready.is_file(), "Incomplete candidate; inspect and remove it before retrying")
            delivery.require(json.loads(delivery.safe_path(ready).read_text(encoding="utf-8")) == expected,
                             "Candidate identity mismatch")
            _, bundle_state = delivery.stage(gh, run_id, attempt, root / "incoming")
            delivery.require(bundle_state == "already staged", "Existing candidate bundle was missing")
            scratch = directory(root / "scratch")
            inspect_candidate(executable(candidate_python(root / "venv")), root,
                              clean_environment(scratch), release, active_packages, run)
            delivery.require(delivery.inspect_release(gh.api, run_id, attempt) == release,
                             "Release changed during validation")
            return expected, "already prepared"
        root.mkdir()
        (root / "incoming").mkdir()
        scratch = root / "scratch"
        scratch.mkdir()
        checked, _ = delivery.stage(gh, run_id, attempt, root / "incoming")
        delivery.require(checked == release, "Release changed before installation")
        bundle = root / "incoming" / release.directory
        env = clean_environment(scratch)
        venv = root / "venv"
        run([uv, "--no-config", "--no-cache", "venv", "--no-project", "--no-python-downloads",
             "--python", base_python, venv], cwd=root, env=env, timeout=120)
        python = executable(candidate_python(venv))
        run([uv, "--no-config", "--no-cache", "pip", "sync", "--python", python,
             "--require-hashes", "--only-binary", ":all:", bundle / "requirements.lock.txt"],
            cwd=root, env=env, timeout=600)
        run([uv, "--no-config", "--no-cache", "pip", "install", "--python", python,
             "--no-deps", "--no-index", "--only-binary", ":all:", bundle / release.wheel],
            cwd=root, env=env, timeout=120)
        run([uv, "--no-config", "pip", "check", "--python", python], cwd=root, env=env, timeout=60)
        inspect_candidate(python, root, env, release, active_packages, run)
        delivery.require(delivery.inspect_release(gh.api, run_id, attempt) == release,
                         "Release changed during validation")
        # A venv is not relocatable. Write a completion marker last; never rename
        # the environment into the active path or modify any service definition.
        marker = root / ".ready.tmp"
        with marker.open("x", encoding="utf-8") as stream:
            json.dump(expected, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        marker.replace(ready)
        return expected, "prepared"


def add_parser(commands):
    parser = commands.add_parser("prepare", help="Build a verified inactive UAT release candidate")
    for name in ("releases", "active-version", "active-packages", "base-python", "uv", "gh"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--attempt", type=int, required=True)
    activate = commands.add_parser("activate-next", help="Discover and activate an authorized idle UAT strategy release")
    for name in ("releases", "inbox", "db", "base-python", "uv", "gh"):
        activate.add_argument("--" + name, required=True)


def cli(args):
    try:
        delivery.require(sys.platform == "win32", "Candidate preparation currently requires Windows")
        delivery.require(bool(os.environ.get("GH_TOKEN")), "A read-only GH_TOKEN is required")
        gh = delivery.GitHub(str(executable(args.gh)))
        if args.command == "activate-next":
            result = activate_next(gh, releases=args.releases, inbox=args.inbox, db=args.db,
                                   base_python=args.base_python, uv=args.uv)
            print(json.dumps(result, indent=2))
            return 0
        result, state = prepare(gh, args.run_id, args.attempt, releases=args.releases,
                                active_version=args.active_version, active_packages=args.active_packages,
                                base_python=args.base_python, uv=args.uv)
        print(json.dumps({**result, "state": state}, indent=2))
        return 0
    except (OSError, ValueError, TypeError, KeyError, AttributeError, SyntaxError, subprocess.SubprocessError) as exc:
        print(f"Release operation failed: {exc}" if type(exc) is ValueError
              else "Release operation failed: invalid metadata or local runtime", file=sys.stderr)
        return 1
    except Exception:
        print("Release operation failed: local service or runtime error", file=sys.stderr)
        return 1


# The public runner's inbox is a notification surface, not a trusted source.
DELIVERY_NAME = re.compile(r"release-([1-9][0-9]*)-run-([1-9][0-9]*)-attempt-([1-9][0-9]*)")


def snapshot_services(db, pointer, base_python):
    """Read-only SCM check. No application service is stopped or reconfigured."""
    import win32service as scm
    from tradeplans.strategy_release import pool_prefix, matches_image, image_prefix, POINTER_ENV
    prefix = pool_prefix(db)
    manager = scm.OpenSCManager(None, None, scm.SC_MANAGER_CONNECT | scm.SC_MANAGER_ENUMERATE_SERVICE)
    try:
        services = scm.EnumServicesStatusEx(manager)
        members = [s for s in services if re.fullmatch(re.escape(prefix) + r"[0-9]{4}", s["ServiceName"])]
        delivery.require(bool(members), "No strategy services provisioned for the selected UAT environment")
        for row in members:
            name = row["ServiceName"]
            service = scm.OpenService(manager, name, scm.SERVICE_QUERY_CONFIG)
            try:
                definition = scm.QueryServiceConfig(service)
                delivery.require(matches_image(definition[3], pointer, name, base_python)
                                 and definition[0] == scm.SERVICE_WIN32_OWN_PROCESS
                                 and definition[1] == scm.SERVICE_DEMAND_START,
                                 "Strategy service does not use the protected current selector")
                payload = definition[3][len(image_prefix(base_python, pointer, name)) + 1:].split()[0]
                _, settings = json.loads(base64.b64decode(payload, altchars=b"-_", validate=True))
                delivery.require(settings.get("TRADEPLANS_DB_PATH") == str(db)
                                 and settings.get(POINTER_ENV) == str(pointer),
                                 "Strategy service environment does not match activation configuration")
            finally:
                scm.CloseServiceHandle(service)
        return all(row["CurrentState"] == scm.SERVICE_STOPPED for row in members)
    finally:
        scm.CloseServiceHandle(manager)


def discover(gh, inbox, active_version, attempts):
    # Bound the number of untrusted directory entries to avoid unbounded API calls.
    candidates = []
    from itertools import islice
    entries = list(islice(directory(inbox).iterdir(), 257))
    delivery.require(len(entries) <= 256, "Too many inbox entries; archive old deliveries")
    for entry in entries:
        match = DELIVERY_NAME.fullmatch(entry.name)
        if not match:
            continue
        release_id, run_id, attempt = map(int, match.groups())
        record = attempts / f"{release_id}.json"
        if record.exists():
            state = json.loads(delivery.safe_path(record).read_text(encoding="ascii"))
            if state.get("state") != "prepared" or state.get("run_id") != run_id or state.get("attempt") != attempt:
                continue
        try:
            release = delivery.inspect_release(gh.api, run_id, attempt)
        except (ValueError, KeyError, TypeError, AttributeError):
            # Untrusted or expired inbox notifications never authorize an install.
            continue
        if (release is not None and release.release_id == release_id
                and entry.name == release.directory
                and version_key(release.version) > version_key(active_version)):
            candidates.append(release)
    return max(candidates, key=lambda r: (version_key(r.version), r.release_id), default=None)


def activate_next(gh, *, releases, inbox, db, base_python, uv,
                  snapshot=snapshot_services, prepare_candidate=prepare):
    """One scheduled invocation; switch only idle strategy workers, never MCP/tunnel."""
    from tradeplans.strategy_release import (atomic_text, current_packages, package_version,
                                             pool_lock, select_release)
    releases = directory(releases)
    inbox = directory(inbox)
    db = delivery.safe_path(db)
    base_python, uv = executable(base_python), executable(uv)
    delivery.require(inbox.name.lower() == "incoming" and not releases.is_relative_to(inbox)
                     and not inbox.is_relative_to(releases), "Release root must be separate from runner inbox")
    pointer = releases / "current"
    attempts = releases / "attempts"
    with file_lock(releases / ".activation.lock"):
        attempts.mkdir(exist_ok=True)
        directory(attempts)
        active = current_packages(pointer)
        active_version = package_version(active)
        release = discover(gh, inbox, active_version, attempts)
        if release is None:
            return {"state": "idle", "version": active_version}
        expected = identity(release)
        record = attempts / f"{release.release_id}.json"
        def mark(state):
            atomic_text(record, json.dumps({**expected, "state": state}, sort_keys=True))
        # Hold the same environment-scoped lock used by strategy start/provision.
        # Do not hold it over network downloads and environment preparation.
        try:
            with pool_lock(db, timeout=0):
                if not snapshot(db, pointer, base_python):
                    return {"state": "deferred", "version": active_version, "target": release.version}
        except LockBusy:
            return {"state": "deferred", "version": active_version, "target": release.version}
        except Exception:
            mark("failed")
            raise
        if record.exists():
            previous = json.loads(delivery.safe_path(record).read_text(encoding="ascii"))
            delivery.require(previous == {**expected, "state": "prepared"}, "Prepared release identity changed")
        else:
            # An interruption after this marker is intentionally not retried.
            mark("preparing")
        try:
            result, _ = prepare_candidate(gh, release.run_id, release.attempt, releases=releases,
                                          active_version=active_version, active_packages=active,
                                          base_python=base_python, uv=uv)
            delivery.require(result == expected, "Prepared release identity changed")
            mark("prepared")
            # Final authorization check outside the maintenance lock.
            delivery.require(delivery.inspect_release(gh.api, release.run_id, release.attempt) == release,
                             "Release authorization changed before activation")
            candidate = releases / release.directory
            ready = delivery.safe_path(candidate / "ready.json")
            delivery.require(json.loads(ready.read_text(encoding="utf-8")) == expected,
                             "Missing or mismatched candidate readiness record")
            from tradeplans.strategy_release import PACKAGES
            delivery.require(package_version(candidate / PACKAGES) == release.version,
                             "Prepared strategy version mismatch")
            try:
                with pool_lock(db, timeout=0):
                    delivery.require(current_packages(pointer) == active, "Current strategy release changed")
                    if not snapshot(db, pointer, base_python):
                        return {"state": "deferred", "version": active_version, "target": release.version}
                    mark("activating")
                    select_release(pointer, candidate)
            except LockBusy:
                return {"state": "deferred", "version": active_version, "target": release.version}
            mark("activated")
            return {"state": "activated", "version": release.version, "previous": active_version}
        except Exception:
            # Never alter the selector on preparation failure. If cutover did
            # succeed but recording failed, the selector remains authoritative.
            if current_packages(pointer) == active:
                mark("failed")
            raise
