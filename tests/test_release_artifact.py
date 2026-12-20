"""Tests for release identity and wheel bundle validation (no broker access)."""

import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile


SCRIPT = Path(__file__).resolve().parents[1] / ".github" / "release_artifact.py"
SPEC = importlib.util.spec_from_file_location("release_artifact", SCRIPT)
release_artifact = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release_artifact)


class TestReleaseArtifact(unittest.TestCase):
    def setUp(self):
        self.sha = "a" * 40
        self.event = {
            "action": "published",
            "release": {"id": 42, "draft": False, "prerelease": False, "tag_name": "v1.2.3"},
        }
        self.context = {
            "ref": "refs/tags/v1.2.3",
            "sha": self.sha,
            "repository": "rrymer/tradeplans",
            "run_id": "123",
            "run_attempt": "1",
        }

    def identity(self, version="1.2.3"):
        return release_artifact.release_identity(self.event, version, **self.context)

    def test_published_stable_release(self):
        identity = self.identity()
        self.assertEqual(identity["commit_sha"], self.sha)
        self.assertEqual(identity["tag"], "v1.2.3")
        self.assertEqual(identity["release_id"], 42)
        self.assertFalse(identity["prerelease"])

    def test_rejects_draft_or_wrong_action(self):
        self.event["release"]["draft"] = True
        with self.assertRaisesRegex(ValueError, "published"):
            self.identity()
        self.event["release"]["draft"] = False
        self.event["action"] = "edited"
        with self.assertRaisesRegex(ValueError, "published"):
            self.identity()

    def test_rejects_wrong_version_or_ref(self):
        with self.assertRaisesRegex(ValueError, "package version"):
            self.identity("1.2.4")
        self.context["ref"] = "refs/heads/main"
        with self.assertRaisesRegex(ValueError, "event ref"):
            self.identity()

    def test_prerelease_must_be_marked(self):
        self.event["release"]["tag_name"] = "v1.2.3.dev1"
        self.context["ref"] = "refs/tags/v1.2.3.dev1"
        with self.assertRaisesRegex(ValueError, "prerelease"):
            self.identity("1.2.3.dev1")
        self.event["release"]["prerelease"] = True
        self.assertTrue(self.identity("1.2.3.dev1")["prerelease"])

    def test_stable_checkout_must_be_on_main(self):
        identity = self.identity()
        with patch.object(release_artifact, "git", side_effect=[self.sha, self.sha]):
            with patch.object(release_artifact.subprocess, "run") as run:
                release_artifact.validate_checkout(identity)
        run.assert_called_once_with(
            ["git", "merge-base", "--is-ancestor", self.sha, "refs/remotes/origin/main"],
            check=True,
        )

    def test_checkout_mismatch_rejected(self):
        with patch.object(release_artifact, "git", return_value="b" * 40):
            with self.assertRaisesRegex(ValueError, "Checked-out commit"):
                release_artifact.validate_checkout(self.identity())

    def test_tag_mismatch_rejected(self):
        with patch.object(release_artifact, "git", side_effect=[self.sha, "b" * 40]):
            with self.assertRaisesRegex(ValueError, "tag does not resolve"):
                release_artifact.validate_checkout(self.identity())

    def uat(self, event_name="push", ref="refs/tags/uat-pr95", **event):
        return release_artifact.uat_identity(
            event_name, {"ref": ref, **event}, "1.2.3",
            **{**self.context, "ref": ref},
        )

    def test_uat_tag_is_not_a_published_release(self):
        identity = self.uat()
        self.assertEqual(identity["build_kind"], "uat")
        self.assertIsNone(identity["release_id"])
        self.assertTrue(identity["prerelease"])
        self.assertEqual(identity["tag"], "uat-pr95")
        self.assertEqual(identity["commit_sha"], self.sha)
        with patch.object(release_artifact, "git", side_effect=[self.sha, self.sha]):
            with patch.object(release_artifact.subprocess, "run") as run:
                release_artifact.validate_checkout(identity)
        run.assert_not_called()

    def test_uat_tag_mismatch_rejected(self):
        with patch.object(release_artifact, "git", side_effect=[self.sha, "b" * 40]):
            with self.assertRaisesRegex(ValueError, "tag does not resolve"):
                release_artifact.validate_checkout(self.uat())

    def test_manual_build_checks_exact_sha_without_tag(self):
        identity = self.uat("workflow_dispatch", "refs/heads/feature/windows-mcp-service")
        self.assertIsNone(identity["tag"])
        self.assertTrue(identity["prerelease"])
        with patch.object(release_artifact, "git", return_value=self.sha) as git:
            with patch.object(release_artifact.subprocess, "run") as run:
                release_artifact.validate_checkout(identity)
        git.assert_called_once_with("rev-parse", "HEAD")
        run.assert_not_called()
        with patch.object(release_artifact, "git", return_value="b" * 40):
            with self.assertRaisesRegex(ValueError, "Checked-out commit"):
                release_artifact.validate_checkout(identity)

    def test_disallowed_uat_events(self):
        for kind, ref, event in (
            ("push", "refs/tags/v1.2.3", {}),
            ("push", "refs/heads/feature", {}),
            ("push", "refs/tags/uat-pr95", {"deleted": True}),
            ("workflow_dispatch", "refs/tags/v1.2.3", {}),
            ("pull_request", "refs/heads/feature", {}),
        ):
            with self.subTest(kind=kind, ref=ref, event=event):
                with self.assertRaises(ValueError):
                    self.uat(kind, ref, **event)

    def test_manifest_records_wheel_and_locks(self):
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp)
            wheel = dist / "tradeplans-1.2.3-py3-none-any.whl"
            with ZipFile(wheel, "w") as archive:
                archive.writestr(
                    "tradeplans-1.2.3.dist-info/METADATA",
                    "Name: tradeplans\nVersion: 1.2.3\n",
                )
            (dist / "uv.lock").write_text("locked", encoding="utf-8")
            (dist / "requirements.lock.txt").write_text("requirements", encoding="utf-8")
            manifest = release_artifact.write_manifest(dist, self.identity())
            self.assertEqual(manifest["wheel"], wheel.name)
            self.assertEqual(manifest["sha256"][wheel.name], hashlib.sha256(wheel.read_bytes()).hexdigest())
            self.assertEqual(set(manifest["sha256"]), {wheel.name, "uv.lock", "requirements.lock.txt"})
            self.assertEqual(json.loads((dist / "manifest.json").read_text()), manifest)
            self.assertIn(f"{manifest['sha256'][wheel.name]}  {wheel.name}", (dist / "SHA256SUMS").read_text())

    def test_rejects_incorrect_wheel_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            wheel = Path(tmp) / "tradeplans-1.2.3-py3-none-any.whl"
            with ZipFile(wheel, "w") as archive:
                archive.writestr(
                    "tradeplans-1.2.3.dist-info/METADATA",
                    "Name: tradeplans\nVersion: 1.2.4\n",
                )
            with self.assertRaisesRegex(ValueError, "metadata"):
                release_artifact.validate_wheel(wheel, "1.2.3")


if __name__ == "__main__":
    unittest.main()
