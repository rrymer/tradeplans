"""Validate a GitHub release or UAT build and record its artifacts."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import tomllib
from email.parser import BytesParser
from pathlib import Path
from zipfile import ZipFile


def release_identity(event, version, *, ref, sha, repository, run_id, run_attempt):
    release = event["release"]
    tag = release["tag_name"]
    if event["action"] != "published" or release["draft"] is not False:
        raise ValueError("Expected a published, non-draft release")
    if tag != f"v{version}":
        raise ValueError(f"Release tag must match the package version: v{version}")
    if ref != f"refs/tags/{tag}":
        raise ValueError("Release event ref does not match the release tag")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Expected an exact release commit SHA")
    if not release["prerelease"] and not re.fullmatch(r"v\d+\.\d+\.\d+", tag):
        raise ValueError("A non-stable package version must be marked as a prerelease")

    return {
        "repository": repository,
        "release_id": release["id"],
        "tag": tag,
        "prerelease": release["prerelease"],
        "commit_sha": sha,
        "package_version": version,
        "workflow_run_id": int(run_id),
        "workflow_run_attempt": int(run_attempt),
    }



def uat_identity(event_name, event, version, *, ref, sha, repository, run_id, run_attempt):
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Expected an exact UAT commit SHA")
    tag = None
    if ref.startswith("refs/tags/uat-") and len(ref) > len("refs/tags/uat-"):
        tag = ref.removeprefix("refs/tags/")
    if event_name == "push":
        if not tag or event.get("deleted") or event.get("ref") != ref:
            raise ValueError("Expected a non-deleted uat-* tag push")
    elif event_name == "workflow_dispatch":
        if not tag and not ref.startswith("refs/heads/"):
            raise ValueError("Manual UAT builds require a branch or uat-* tag")
    else:
        raise ValueError("Unsupported UAT build event")

    return {
        "repository": repository,
        "build_kind": "uat",
        "release_id": None,
        "tag": tag,
        "source_ref": ref,
        "prerelease": True,
        "commit_sha": sha,
        "package_version": version,
        "workflow_run_id": int(run_id),
        "workflow_run_attempt": int(run_attempt),
    }


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def validate_checkout(identity):
    sha = identity["commit_sha"]
    if git("rev-parse", "HEAD") != sha:
        raise ValueError("Checked-out commit differs from the build event SHA")
    if identity["tag"] is not None and git(
        "rev-parse", "--verify", f"refs/tags/{identity['tag']}^{{commit}}"
    ) != sha:
        raise ValueError("Build tag does not resolve to the build event SHA")
    # Prereleases may be built for UAT from a feature branch. Production
    # deployment must independently reject them (and recheck main ancestry).
    if not identity["prerelease"]:
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", sha, "refs/remotes/origin/main"],
            check=True,
        )


def validate_wheel(wheel, version):
    if wheel.name != f"tradeplans-{version}-py3-none-any.whl":
        raise ValueError("Expected the versioned, platform-independent TradePlans wheel")
    with ZipFile(wheel) as archive:
        members = [p for p in archive.namelist() if p.endswith(".dist-info/METADATA")]
        if len(members) != 1:
            raise ValueError("Expected exactly one wheel METADATA entry")
        metadata = BytesParser().parsebytes(archive.read(members[0]))
        if metadata["Name"] != "tradeplans" or metadata["Version"] != version:
            raise ValueError("Wheel metadata does not match the release package")


def write_manifest(dist, identity):
    wheels = list(dist.glob("*.whl"))
    if len(wheels) != 1:
        raise ValueError("Expected exactly one built wheel")
    validate_wheel(wheels[0], identity["package_version"])
    files = [wheels[0], dist / "uv.lock", dist / "requirements.lock.txt"]
    digests = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in files
    }
    manifest = {**identity, "wheel": wheels[0].name, "sha256": digests}
    (dist / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (dist / "SHA256SUMS").write_text(
        "".join(f"{digest}  {name}\n" for name, digest in sorted(digests.items())),
        encoding="utf-8",
    )
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("validate", "manifest"))
    args = parser.parse_args()
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    version = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    context = dict(
        ref=os.environ["GITHUB_REF"],
        sha=os.environ["GITHUB_SHA"],
        repository=os.environ["GITHUB_REPOSITORY"],
        run_id=os.environ["GITHUB_RUN_ID"],
        run_attempt=os.environ["GITHUB_RUN_ATTEMPT"],
    )
    event_name = os.environ["GITHUB_EVENT_NAME"]
    if event_name == "release":
        identity = release_identity(event, version, **context)
    else:
        identity = uat_identity(event_name, event, version, **context)
    validate_checkout(identity)
    if args.command == "manifest":
        result = write_manifest(Path("dist"), identity)
    else:
        result = identity
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
