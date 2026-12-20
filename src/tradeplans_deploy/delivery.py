"""Read-only release retrieval and verification; never install or run a wheel.

Also usable as an operator-installed standalone script with isolated Python.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
from urllib.parse import quote
from zipfile import BadZipFile, ZipFile

REPO = "rrymer/tradeplans"
WORKFLOW = ".github/workflows/release-wheel.yml"
OWNER = REPO.split("/")[0]
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
# Canonical versions used by the release builder; no path separators.
TAG = re.compile(r"v(\d+\.\d+\.\d+(?:(?:a|b|rc)\d+|\.dev\d+)?)")
LIMIT = 100 * 1024 * 1024


def require(condition, message):
    if not condition:
        raise ValueError(message)


def positive(value):
    return type(value) is int and value > 0


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class GitHub:
    """Use the operator's trusted gh binary; no shell or repository code."""

    def __init__(self, gh):
        self.gh = gh

    def _call(self, args, *, output=None, timeout=120):
        result = subprocess.run(
            [self.gh, *args], stdout=output if output is not None else subprocess.PIPE,
            stderr=subprocess.PIPE, check=False, timeout=timeout,
        )
        if result.returncode:
            raise ValueError("GitHub API or attestation verification failed")
        return result.stdout

    def api(self, endpoint):
        return json.loads(self._call(["api", "--hostname", "github.com",
                                      f"repos/{REPO}/{endpoint}"]))

    def download(self, artifact_id, destination):
        with destination.open("xb") as output:
            self._call(["api", "--hostname", "github.com",
                        f"repos/{REPO}/actions/artifacts/{artifact_id}/zip"],
                       output=output)

    def verify(self, path, release):
        self._call([
            "attestation", "verify", str(path), "--hostname", "github.com",
            "--repo", REPO, "--signer-workflow", f"{REPO}/{WORKFLOW}",
            "--source-ref", f"refs/tags/{release.tag}",
            "--source-digest", release.sha, "--signer-digest", release.sha,
            "--deny-self-hosted-runners", "--predicate-type", "https://slsa.dev/provenance/v1",
        ])


@dataclass(frozen=True)
class Release:
    release_id: int
    tag: str
    sha: str
    run_id: int
    attempt: int
    artifact_id: int
    artifact_digest: str
    artifact_size: int

    @property
    def version(self):
        return self.tag[1:]

    @property
    def wheel(self):
        return f"tradeplans-{self.version}-py3-none-any.whl"

    @property
    def files(self):
        return {self.wheel, "uv.lock", "requirements.lock.txt", "manifest.json", "SHA256SUMS"}

    @property
    def directory(self):
        return f"release-{self.release_id}-run-{self.run_id}-attempt-{self.attempt}"


def inspect_release(api, run_id, attempt):
    """Return a delivery candidate, or None for an otherwise valid stable release."""
    require(positive(run_id) and positive(attempt), "Invalid workflow run identity")
    run = api(f"actions/runs/{run_id}")
    require(
        run.get("id") == run_id and run.get("run_attempt") == attempt
        and run.get("event") == "release" and run.get("status") == "completed"
        and run.get("conclusion") == "success"
        and run.get("repository", {}).get("full_name") == REPO
        and run.get("head_repository", {}).get("full_name") == REPO
        and run.get("actor", {}).get("login") == OWNER
        and run.get("triggering_actor", {}).get("login") == OWNER,
        "Expected the current successful maintainer release run in the canonical repository",
    )
    workflow = api("actions/workflows/release-wheel.yml")
    require(run.get("workflow_id") == workflow.get("id")
            and positive(workflow.get("id")) and workflow.get("path") == WORKFLOW,
            "Unexpected release build workflow")
    tag, sha = run.get("head_branch"), run.get("head_sha")
    require(isinstance(tag, str) and TAG.fullmatch(tag)
            and isinstance(sha, str) and SHA.fullmatch(sha), "Invalid release tag or SHA")
    require(run.get("path") in (WORKFLOW, f"{WORKFLOW}@refs/tags/{tag}"),
            "Unexpected workflow path")
    release = api(f"releases/tags/{quote(tag, safe='')}")
    require(positive(release.get("id")) and release.get("tag_name") == tag
            and release.get("draft") is False and release.get("published_at")
            and type(release.get("prerelease")) is bool,
            "Expected a published release matching the run")
    if not release["prerelease"]:
        return None
    require(release.get("immutable") is True, "UAT delivery requires an immutable prerelease")

    # Peel annotated tags using GitHub's Git data API, not target_commitish.
    obj = api(f"git/ref/tags/{quote(tag, safe='')}")["object"]
    for _ in range(8):
        if obj.get("type") != "tag":
            break
        require(isinstance(obj.get("sha"), str) and SHA.fullmatch(obj["sha"]),
                "Invalid annotated tag object")
        obj = api(f"git/tags/{obj['sha']}")["object"]
    require(obj.get("type") == "commit" and obj.get("sha") == sha,
            "Release tag does not resolve to the built SHA")
    commit = api(f"commits/{sha}")
    require(commit.get("sha") == sha
            and commit.get("commit", {}).get("verification", {}).get("verified") is True,
            "Release commit must have a GitHub-verified signature")
    compare = api(f"compare/{sha}...main")
    require(compare.get("status") in ("ahead", "identical")
            and compare.get("merge_base_commit", {}).get("sha") == sha,
            "Release commit must be an ancestor of canonical main")

    # Confirm the exact attempt and its successful build job, not another run.
    jobs = api(f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
    entries = jobs["jobs"]
    require(jobs.get("total_count") == len(entries), "Unexpected paginated job list")
    builds = [job for job in entries if job.get("name") == "Build and attest wheel"]
    require(len(builds) == 1 and builds[0].get("conclusion") == "success",
            "Expected a successful wheel build in this attempt")
    release_id = release["id"]
    name = f"tradeplans-release-{release_id}-{attempt}"
    listing = api(f"actions/runs/{run_id}/artifacts?per_page=100&name={name}")
    artifacts = listing["artifacts"]
    require(listing.get("total_count") == len(artifacts) == 1,
            "Expected exactly one artifact for this release attempt")
    artifact = artifacts[0]
    digest = artifact.get("digest")
    size = artifact.get("size_in_bytes")
    require(artifact.get("name") == name and positive(artifact.get("id"))
            and artifact.get("expired") is False and positive(size) and size <= LIMIT
            and isinstance(digest, str) and digest.startswith("sha256:")
            and DIGEST.fullmatch(digest[7:]), "Invalid release artifact metadata")
    linked_run = artifact.get("workflow_run")
    if linked_run is not None:
        require(linked_run.get("id") == run_id and linked_run.get("head_sha") == sha,
                "Artifact belongs to a different run")
    return Release(release_id, tag, sha, run_id, attempt, artifact["id"], digest[7:], size)


def safe_path(path):
    """Require a local absolute path without symlinks/reparse points."""
    path = Path(path)
    require(path.is_absolute() and not str(path).startswith(("\\\\", "//")),
            "Expected an absolute local path")
    require(".." not in path.parts, "Parent traversal is prohibited")
    for entry in [*reversed(path.parents), path]:
        if not entry.exists():
            raise ValueError("Required local path does not exist")
        info = entry.lstat()
        require(not stat.S_ISLNK(info.st_mode)
                and not getattr(info, "st_file_attributes", 0) & 0x400,
                "Symlinks and reparse points are prohibited")
    return path


def extract_bundle(archive, destination, release):
    with ZipFile(archive) as bundle:
        entries = bundle.infolist()
        require(len(entries) == len(release.files)
                and {entry.filename for entry in entries} == release.files,
                "Unexpected archive contents")
        require(sum(entry.file_size for entry in entries) <= LIMIT,
                "Uncompressed bundle exceeds size limit")
        for entry in entries:
            require(not entry.is_dir() and not stat.S_ISLNK(entry.external_attr >> 16)
                    and not entry.flag_bits & 1, "Unexpected archive entry type")
            # Never use extractall; only exact, allowlisted flat filenames.
            with bundle.open(entry) as source, (destination / entry.filename).open("xb") as output:
                shutil.copyfileobj(source, output)


def verify_bundle(directory, release, verify):
    require({p.name for p in directory.iterdir()} == release.files, "Unexpected bundle contents")
    for name in sorted(release.files):
        path = safe_path(directory / name)
        require(path.is_file() and path.stat().st_size <= LIMIT, "Invalid bundle file")
        verify(path, release)

    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    expected = {
        "repository": REPO, "release_id": release.release_id, "prerelease": True,
        "tag": release.tag, "commit_sha": release.sha, "package_version": release.version,
        "workflow_run_id": release.run_id, "workflow_run_attempt": release.attempt,
        "wheel": release.wheel,
    }
    require(set(manifest) == set(expected) | {"sha256"} and all(
        type(manifest[key]) is type(value) and manifest[key] == value
        for key, value in expected.items()), "Manifest release identity mismatch")
    checks = manifest["sha256"]
    files = {release.wheel, "uv.lock", "requirements.lock.txt"}
    require(isinstance(checks, dict) and set(checks) == files, "Invalid manifest checksum set")
    for name in files:
        require(isinstance(checks[name], str) and DIGEST.fullmatch(checks[name])
                and sha256(directory / name) == checks[name], "Bundle checksum mismatch")
    sums = "".join(f"{checks[name]}  {name}\n" for name in sorted(files))
    require((directory / "SHA256SUMS").read_bytes() == sums.encode("ascii"),
            "SHA256SUMS mismatch")


def stage(gh, run_id, attempt, inbox):
    release = inspect_release(gh.api, run_id, attempt)
    require(release is not None, "Only UAT prereleases can be delivered")
    inbox = safe_path(inbox)
    require(inbox.is_dir() and inbox.name.lower() == "incoming", "Expected dedicated incoming directory")
    final = inbox / release.directory
    if final.exists() or final.is_symlink():
        verify_bundle(safe_path(final), release, gh.verify)
        require(inspect_release(gh.api, run_id, attempt) == release, "Release changed during verification")
        return release, "already staged"
    with tempfile.TemporaryDirectory(prefix=".delivery-", dir=inbox) as temp:
        scratch = Path(temp)
        archive = scratch / "bundle.zip"
        gh.download(release.artifact_id, archive)
        require(archive.stat().st_size == release.artifact_size
                and sha256(archive) == release.artifact_digest, "Artifact archive digest or size mismatch")
        bundle = scratch / "bundle"
        bundle.mkdir()
        extract_bundle(archive, bundle, release)
        verify_bundle(bundle, release, gh.verify)
        require(inspect_release(gh.api, run_id, attempt) == release, "Release changed during verification")
        # Windows rename refuses an existing destination. Never overwrite a staged bundle.
        require(not final.exists() and not final.is_symlink(), "Stage destination already exists")
        bundle.rename(final)
    return release, "staged"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("inspect", "stage"))
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--attempt", type=int, required=True)
    parser.add_argument("--gh", required=True)
    parser.add_argument("--inbox")
    args = parser.parse_args(argv)
    try:
        require(bool(os.environ.get("GH_TOKEN")), "A read-only GH_TOKEN is required")
        gh = GitHub(str(safe_path(args.gh)))
        if args.command == "inspect":
            release = inspect_release(gh.api, args.run_id, args.attempt)
            if os.environ.get("GITHUB_OUTPUT"):
                with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                    output.write(f"eligible={'true' if release else 'false'}\n")
            print("Eligible immutable UAT prerelease" if release else "Stable release: delivery skipped")
        else:
            require(args.inbox is not None, "A dedicated UAT inbox is required")
            release, result = stage(gh, args.run_id, args.attempt, args.inbox)
            print(f"Release {release.release_id} {release.tag} {release.sha}: {result} ({release.directory})")
    except (ValueError, OSError, KeyError, TypeError, AttributeError, BadZipFile,
            subprocess.SubprocessError) as exc:
        # Do not emit payloads, credentials, local file contents, or API responses.
        print(f"Delivery failed: {exc}" if type(exc) is ValueError else "Delivery failed: invalid metadata or local runtime")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
