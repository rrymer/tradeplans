"""Credential-free tests of the prerelease delivery trust boundary."""
import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from tradeplans_deploy import delivery as d


class FakeGitHub:
    def __init__(self):
        self.release = d.Release(42, "v0.5.0.dev1", "a" * 40, 123, 2, 99, "b" * 64, 100)
        r = self.release
        self.data = {
            "actions/runs/123": {
                "id": 123, "run_attempt": 2, "event": "release", "status": "completed",
                "conclusion": "success", "repository": {"full_name": d.REPO},
                "head_repository": {"full_name": d.REPO},
                "actor": {"login": d.OWNER}, "triggering_actor": {"login": d.OWNER},
                "workflow_id": 7, "head_branch": r.tag, "head_sha": r.sha, "path": d.WORKFLOW,
            },
            "actions/workflows/release-wheel.yml": {"id": 7, "path": d.WORKFLOW},
            f"releases/tags/{r.tag}": {
                "id": 42, "tag_name": r.tag, "draft": False, "prerelease": True,
                "published_at": "2026-12-20T12:00:00Z", "immutable": True,
            },
            f"git/ref/tags/{r.tag}": {"object": {"type": "commit", "sha": r.sha}},
            f"commits/{r.sha}": {"sha": r.sha, "commit": {"verification": {"verified": True}}},
            f"compare/{r.sha}...main": {"status": "ahead", "merge_base_commit": {"sha": r.sha}},
            "actions/runs/123/attempts/2/jobs?per_page=100": {
                "total_count": 1, "jobs": [{"name": "Build and attest wheel", "conclusion": "success"}],
            },
            "actions/runs/123/artifacts?per_page=100&name=tradeplans-release-42-2": {
                "total_count": 1, "artifacts": [{
                    "id": 99, "name": "tradeplans-release-42-2", "expired": False,
                    "size_in_bytes": 100, "digest": "sha256:" + r.artifact_digest,
                    "workflow_run": {"id": 123, "head_sha": r.sha},
                }],
            },
        }
        self.verifications = []
        self.downloads = 0
        self.archive = None
        self.reject = None

    def api(self, endpoint):
        return copy.deepcopy(self.data[endpoint])

    def verify(self, path, release):
        if path.name == self.reject:
            raise ValueError("Simulated provenance failure")
        self.verifications.append((path.name, release.sha))

    def download(self, artifact_id, destination):
        if artifact_id != 99:
            raise AssertionError("Wrong artifact")
        self.downloads += 1
        destination.write_bytes(self.archive)


def bundle_bytes(release):
    contents = {release.wheel: b"wheel bytes", "uv.lock": b"locked", "requirements.lock.txt": b"requirements"}
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()}
    manifest = {
        "repository": d.REPO, "release_id": release.release_id, "tag": release.tag,
        "prerelease": True, "commit_sha": release.sha, "package_version": release.version,
        "workflow_run_id": release.run_id, "workflow_run_attempt": release.attempt,
        "wheel": release.wheel, "sha256": hashes,
    }
    contents["manifest.json"] = json.dumps(manifest).encode()
    contents["SHA256SUMS"] = "".join(f"{hashes[n]}  {n}\n" for n in sorted(hashes)).encode()
    return contents


class TestDelivery(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()
        self.r = self.gh.release
        self.run = self.gh.data["actions/runs/123"]
        self.release = self.gh.data[f"releases/tags/{self.r.tag}"]
        self.artifact = self.gh.data[
            "actions/runs/123/artifacts?per_page=100&name=tradeplans-release-42-2"
        ]["artifacts"][0]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.inbox = self.root / "incoming"
        self.inbox.mkdir()

    def inspect(self):
        return d.inspect_release(self.gh.api, 123, 2)

    def archive(self, contents=None):
        path = self.root / "bundle.zip"
        with ZipFile(path, "w") as archive:
            for name, data in (contents if contents is not None else bundle_bytes(self.r)).items():
                archive.writestr(name, data)
        self.gh.archive = path.read_bytes()
        self.artifact["size_in_bytes"] = len(self.gh.archive)
        self.artifact["digest"] = "sha256:" + d.sha256(path)

    def test_valid_release_and_annotated_tag(self):
        self.assertEqual(self.inspect(), self.r)
        tag = "c" * 40
        self.gh.data[f"git/ref/tags/{self.r.tag}"]["object"] = {"type": "tag", "sha": tag}
        self.gh.data[f"git/tags/{tag}"] = {"object": {"type": "commit", "sha": self.r.sha}}
        self.assertEqual(self.inspect(), self.r)

    def test_stable_is_skipped(self):
        self.release["prerelease"] = False
        self.assertIsNone(self.inspect())
        with self.assertRaises(ValueError):
            d.stage(self.gh, 123, 2, self.inbox)

    def test_reject_untrusted_or_unsuccessful_runs(self):
        for field, value in (
            ("event", "push"), ("event", "pull_request"), ("status", "in_progress"),
            ("conclusion", "failure"), ("run_attempt", 3), ("workflow_id", 8),
            ("head_repository", {"full_name": "fork/tradeplans"}),
            ("repository", {"full_name": "other/tradeplans"}),
            ("actor", {"login": "other"}), ("triggering_actor", {"login": "other"}),
            ("head_branch", "uat-123"), ("head_branch", "../bad"),
            ("head_sha", "not-a-sha"), ("path", "other.yml"),
        ):
            with self.subTest(field=field, value=value):
                with patch.dict(self.run, {field: value}):
                    with self.assertRaises(ValueError):
                        self.inspect()

    def test_reject_invalid_release_metadata(self):
        for field, value in (("draft", True), ("immutable", False), ("published_at", None),
                             ("tag_name", "other"), ("id", True), ("prerelease", "true")):
            with self.subTest(field=field), patch.dict(self.release, {field: value}):
                with self.assertRaises(ValueError):
                    self.inspect()

    def test_reject_tag_mismatch_off_main_and_unsigned(self):
        obj = self.gh.data[f"git/ref/tags/{self.r.tag}"]["object"]
        with patch.dict(obj, sha="b" * 40):
            with self.assertRaisesRegex(ValueError, "tag"):
                self.inspect()
        compare = self.gh.data[f"compare/{self.r.sha}...main"]
        with patch.dict(compare, status="diverged"):
            with self.assertRaisesRegex(ValueError, "ancestor"):
                self.inspect()
        verified = self.gh.data[f"commits/{self.r.sha}"]["commit"]["verification"]
        with patch.dict(verified, verified=False):
            with self.assertRaisesRegex(ValueError, "signature"):
                self.inspect()

    def test_reject_missing_build_and_invalid_artifact(self):
        jobs = self.gh.data["actions/runs/123/attempts/2/jobs?per_page=100"]["jobs"]
        with patch.dict(jobs[0], conclusion="failure"):
            with self.assertRaisesRegex(ValueError, "build"):
                self.inspect()
        for field, value in (("expired", True), ("digest", "md5:x"), ("size_in_bytes", d.LIMIT + 1),
                             ("name", "wrong"), ("workflow_run", {"id": 456, "head_sha": self.r.sha})):
            with self.subTest(field=field), patch.dict(self.artifact, {field: value}):
                with self.assertRaises(ValueError):
                    self.inspect()

    def test_stage_and_idempotent_reverification(self):
        self.archive()
        r, result = d.stage(self.gh, 123, 2, self.inbox)
        self.assertEqual(result, "staged")
        final = self.inbox / r.directory
        self.assertEqual({f.name for f in final.iterdir()}, r.files)
        self.assertEqual(len(self.gh.verifications), 5)
        self.assertEqual(d.stage(self.gh, 123, 2, self.inbox)[1], "already staged")
        self.assertEqual(self.gh.downloads, 1)
        self.assertEqual(len(self.gh.verifications), 10)
        (final / r.wheel).write_bytes(b"mutated")
        with self.assertRaisesRegex(ValueError, "checksum"):
            d.stage(self.gh, 123, 2, self.inbox)
        self.assertEqual((final / r.wheel).read_bytes(), b"mutated")

    def test_corrupt_archive_never_staged(self):
        self.archive()
        self.gh.archive = b"corrupted"
        with self.assertRaisesRegex(ValueError, "archive digest"):
            d.stage(self.gh, 123, 2, self.inbox)
        self.assertEqual(list(self.inbox.iterdir()), [])

    def test_zip_traversal_never_extracted(self):
        contents = bundle_bytes(self.r)
        contents["../escape.txt"] = contents.pop("uv.lock")
        self.archive(contents)
        with self.assertRaisesRegex(ValueError, "archive contents"):
            d.stage(self.gh, 123, 2, self.inbox)
        self.assertEqual(list(self.inbox.iterdir()), [])
        self.assertFalse((self.root / "escape.txt").exists())

    def test_attestation_failure_never_staged(self):
        self.archive()
        self.gh.reject = "manifest.json"
        with self.assertRaisesRegex(ValueError, "provenance"):
            d.stage(self.gh, 123, 2, self.inbox)
        self.assertEqual(list(self.inbox.iterdir()), [])

    def test_manifest_wrong_attempt_never_staged(self):
        contents = bundle_bytes(self.r)
        manifest = json.loads(contents["manifest.json"])
        manifest["workflow_run_attempt"] = 1
        contents["manifest.json"] = json.dumps(manifest).encode()
        self.archive(contents)
        with self.assertRaisesRegex(ValueError, "identity"):
            d.stage(self.gh, 123, 2, self.inbox)
        self.assertEqual(list(self.inbox.iterdir()), [])

    def test_checksums_and_manifest_tampering(self):
        for name in ("uv.lock", "SHA256SUMS"):
            with self.subTest(name=name):
                contents = bundle_bytes(self.r)
                contents[name] = b"tampered"
                self.archive(contents)
                with self.assertRaises(ValueError):
                    d.stage(self.gh, 123, 2, self.inbox)
                self.assertEqual(list(self.inbox.iterdir()), [])

    def test_recheck_release_at_stage_boundary(self):
        self.archive()
        original = self.gh.verify

        def change_release(path, release):
            original(path, release)
            self.release["immutable"] = False

        with patch.object(self.gh, "verify", side_effect=change_release):
            with self.assertRaises(ValueError):
                d.stage(self.gh, 123, 2, self.inbox)
        self.assertEqual(list(self.inbox.iterdir()), [])

    def test_gh_provenance_constraints(self):
        gh = d.GitHub("/trusted/gh")
        with patch.object(gh, "_call") as call:
            gh.verify(Path("wheel.whl"), self.r)
        args = call.call_args.args[0]
        for flag, value in (
            ("--repo", d.REPO), ("--signer-workflow", f"{d.REPO}/{d.WORKFLOW}"),
            ("--signer-digest", self.r.sha), ("--source-digest", self.r.sha),
            ("--source-ref", f"refs/tags/{self.r.tag}"),
        ):
            self.assertEqual(args[args.index(flag) + 1], value)
        self.assertIn("--deny-self-hosted-runners", args)

    def test_workflow_is_default_branch_release_gated_and_opt_in(self):
        import yaml

        workflow = Path(__file__).resolve().parents[1] / ".github/workflows/uat-delivery.yml"
        data = yaml.load(workflow.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        self.assertEqual(data["on"], {
            "workflow_run": {"workflows": ["Release wheel"], "types": ["completed"]},
        })
        gate = data["jobs"]["authorize"]
        self.assertEqual(gate["runs-on"], "ubuntu-latest")
        self.assertIn("github.ref == 'refs/heads/main'", gate["if"])
        self.assertIn("github.event.workflow_run.event == 'release'", gate["if"])
        stage = data["jobs"]["stage"]
        self.assertEqual(stage["needs"], "authorize")
        self.assertIn("TRADEPLANS_UAT_DELIVERY_ENABLED == 'true'", stage["if"])
        self.assertEqual(stage["environment"], "uat-delivery")
        self.assertEqual(stage["runs-on"], ["self-hosted", "Windows", "X64", "tradeplans-uat-delivery"])
        self.assertEqual(set(stage["permissions"].values()), {"read"})
        self.assertEqual(len(stage["steps"]), 1)
        self.assertNotIn("uses", stage["steps"][0])
        self.assertIn("-I -S $env:DELIVERY_SCRIPT stage", stage["steps"][0]["run"])

    def test_inbox_must_be_isolated(self):
        self.archive()
        with self.assertRaisesRegex(ValueError, "incoming"):
            d.stage(self.gh, 123, 2, self.root)
        self.assertEqual(self.gh.downloads, 0)


if __name__ == "__main__":
    unittest.main()
