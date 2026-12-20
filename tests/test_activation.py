"""Candidate preparation: no network, brokerage, package installation or SCM."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from tradeplans_deploy import activation as a, delivery as d
from tests.test_delivery import FakeGitHub, bundle_bytes


class TestActivation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.releases = self.root / "releases"
        self.active = self.root / "active-packages"
        self.releases.mkdir()
        self.active.mkdir()
        schema = self.active / a.SCHEMA
        schema.parent.mkdir(parents=True)
        schema.write_text("schema", encoding="utf-8")
        (self.active / a.DATABASE_MODULE).write_text("SCHEMA_VERSION = 8\n", encoding="utf-8")
        info = self.active / "tradeplans-0.5.0.dev0.dist-info"
        info.mkdir()
        (info / "METADATA").write_text("Name: tradeplans\nVersion: 0.5.0.dev0\n", encoding="utf-8")
        self.base = self.root / "python.exe"
        self.uv = self.root / "uv.exe"
        self.base.touch()
        self.uv.touch()
        self.gh = FakeGitHub()
        r = self.gh.release
        zip_path = self.root / "artifact.zip"
        with ZipFile(zip_path, "w") as archive:
            for name, data in bundle_bytes(r).items():
                archive.writestr(name, data)
        self.gh.archive = zip_path.read_bytes()
        artifact = self.gh.data["actions/runs/123/artifacts?per_page=100&name=tradeplans-release-42-2"]["artifacts"][0]
        artifact.update(size_in_bytes=len(self.gh.archive), digest="sha256:" + d.sha256(zip_path))
        self.calls = []
        self.fail = None
        self.schema = "schema"
        self.schema_version = 8
        self.version = r.version

    def run_command(self, args, *, cwd, env, timeout):
        args = [str(arg) for arg in args]
        self.calls.append(args)
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("SCHWAB_KEYCHAIN_ACCOUNT", env)
        self.assertNotIn("UV_DEFAULT_INDEX", env)
        self.assertEqual(env["TRADEPLANS_ENV_DIR"], str(cwd / "scratch"))
        if self.fail and self.fail in args:
            raise ValueError("simulated failure")
        if "venv" in args:
            python = a.candidate_python(cwd / "venv")
            python.parent.mkdir(parents=True)
            python.touch()
        if "-c" in args:
            packages = cwd / "venv" / "packages"
            schema = packages / a.SCHEMA
            schema.parent.mkdir(parents=True, exist_ok=True)
            schema.write_text(self.schema, encoding="utf-8")
            (packages / a.DATABASE_MODULE).write_text(f"SCHEMA_VERSION = {self.schema_version}\n", encoding="utf-8")
            return json.dumps([self.version, str(packages)])
        return ""

    def prepare(self, **kw):
        args = dict(releases=self.releases, active_version="0.5.0.dev0", active_packages=self.active,
                    base_python=self.base, uv=self.uv, run=self.run_command)
        args.update(kw)
        return a.prepare(self.gh, 123, 2, **args)

    @property
    def candidate(self):
        return self.releases / self.gh.release.directory

    def test_prepare_and_idempotence(self):
        with patch.dict(os.environ, {"GH_TOKEN": "not-forwarded", "SCHWAB_KEYCHAIN_ACCOUNT": "not-forwarded",
                                     "UV_DEFAULT_INDEX": "https://invalid.example"}):
            identity, result = self.prepare()
            self.assertEqual(result, "prepared")
            self.assertEqual(identity["tag"], self.gh.release.tag)
            self.assertEqual(self.gh.downloads, 1)
            self.assertTrue((self.candidate / "ready.json").is_file())
            self.assertTrue(any("--require-hashes" in args and "--only-binary" in args for args in self.calls))
            self.assertTrue(any("--no-deps" in args and "--no-index" in args for args in self.calls))
            n = len(self.calls)
            self.assertEqual(self.prepare()[1], "already prepared")
            self.assertEqual(self.gh.downloads, 1)
            self.assertFalse(any("sync" in args or "install" in args or "venv" in args for args in self.calls[n:]))

    def test_invalid_release_never_installs(self):
        self.gh.data[f"releases/tags/{self.gh.release.tag}"]["immutable"] = False
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertFalse(self.calls)
        self.assertFalse(self.candidate.exists())

    def test_attestation_failure_never_installs(self):
        self.gh.reject = self.gh.release.wheel
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(self.calls, [])
        self.assertFalse((self.candidate / "ready.json").exists())

    def test_partial_install_blocks_retry(self):
        self.fail = "sync"
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertFalse((self.candidate / "ready.json").exists())
        self.fail = None
        with self.assertRaisesRegex(ValueError, "Incomplete candidate"):
            self.prepare()

    def test_schema_change_blocks_readiness(self):
        self.schema = "different schema"
        with self.assertRaisesRegex(ValueError, "schema differs"):
            self.prepare()
        self.assertFalse((self.candidate / "ready.json").exists())

    def test_schema_version_change_blocks_readiness(self):
        self.schema_version = 9
        with self.assertRaisesRegex(ValueError, "schema differs"):
            self.prepare()
        self.assertFalse((self.candidate / "ready.json").exists())

    def test_wrong_installed_version_blocks_readiness(self):
        self.version = "0.5.0.dev99"
        with self.assertRaisesRegex(ValueError, "version does not match"):
            self.prepare()
        self.assertFalse((self.candidate / "ready.json").exists())

    def test_duplicate_or_downgrade_not_installed(self):
        info = self.active / "tradeplans-0.5.0.dev0.dist-info" / "METADATA"
        for version in ("0.5.0.dev1", "0.5.0.dev2"):
            info.write_text(f"Name: tradeplans\nVersion: {version}\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "newer"):
                self.prepare(active_version=version)
        self.assertEqual(self.calls, [])

    def test_active_version_mismatch(self):
        with self.assertRaisesRegex(ValueError, "configured baseline"):
            self.prepare(active_version="0.4.0")
        self.assertEqual(self.calls, [])

    def test_version_order(self):
        ordered = ["0.5.0.dev2", "0.5.0.dev10", "0.5.0a1", "0.5.0b1", "0.5.0rc1", "0.5.0", "0.5.1.dev1"]
        self.assertEqual(sorted(ordered, key=a.version_key), ordered)


if __name__ == "__main__":
    unittest.main()
