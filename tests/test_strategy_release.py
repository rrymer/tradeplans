"""Side-by-side release selection, notification authorization and worker version tests."""
import json
import base64
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch, MagicMock

from tradeplans import strategy_release as s
from tradeplans_deploy import activation as a, delivery as d
from tests.test_delivery import FakeGitHub


def install_fake(root, version, *, example=False):
    packages = root / s.PACKAGES
    packages.mkdir(parents=True)
    info = packages / f"tradeplans-{version}.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(f"Name: tradeplans\nVersion: {version}\n", encoding="utf-8")
    if example:
        code = packages / "tradeplans"
        code.mkdir()
        (code / "__init__.py").write_text("", encoding="utf-8")
        (code / "service_host.py").write_text(f"print({version!r})", encoding="utf-8")
    return packages


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.pointer = self.root / "current"
        self.baseline = self.root / "baseline"
        self.next = self.root / "release-1-run-2-attempt-1"
        install_fake(self.baseline, "0.5.0.dev1", example=True)
        install_fake(self.next, "0.5.0.dev2", example=True)
        self.pointer.write_text("baseline\n", encoding="ascii")

    def test_atomic_selection_and_bootstrap_resolve(self):
        def worker():
            return subprocess.check_output([sys.executable, "-I", "-S", "-c", s.BOOTSTRAP,
                                            str(self.pointer), "name", "payload"], text=True).strip()
        self.assertEqual(worker(), "0.5.0.dev1")
        s.select_release(self.pointer, self.next)
        self.assertEqual(worker(), "0.5.0.dev2")
        self.assertEqual(s.package_version(s.current_packages(self.pointer)), "0.5.0.dev2")
        self.assertTrue((self.baseline / s.PACKAGES).exists())

    def test_failed_replace_preserves_old_current(self):
        with patch.object(s.os, "replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                s.select_release(self.pointer, self.next)
        self.assertEqual(self.pointer.read_text().strip(), "baseline")
        self.assertFalse(list(self.root.glob(".switch-*")))

    def test_traversal_and_arbitrary_path_rejected(self):
        for invalid in ("../baseline", str(self.next), "unknown", "baseline/venv"):
            self.pointer.write_text(invalid, encoding="ascii")
            with self.assertRaises(ValueError):
                s.current_packages(self.pointer)

    def test_version_metadata_does_not_import_packages(self):
        init = self.baseline / s.PACKAGES / "tradeplans/__init__.py"
        init.write_text("raise AssertionError('must not import')", encoding="utf-8")
        self.assertEqual(s.package_version(s.current_packages(self.pointer)), "0.5.0.dev1")

    def test_image_match(self):
        name = "tradeplans-test"
        base = self.root / "python.exe"
        image = s.image_prefix(base, self.pointer, name) + " cGF5bG9hZA== S-1-5-21-100"
        self.assertTrue(s.matches_image(image, self.pointer, name, base))
        self.assertTrue(s.matches_image(image, self.pointer, name))
        self.assertFalse(s.matches_image(image + " extra", self.pointer, name, base))
        self.assertFalse(s.matches_image(image, self.next, name, base))
        self.assertFalse(s.matches_image(image, self.pointer, name, self.root / "other.exe"))

    def test_stale_worker_version_not_reported(self):
        db = self.root / "positions.sqlite3"
        name = s.pool_prefix(db) + "0001"
        s.worker_report(db, name, 42, "time-1", "0.5.0.dev1")
        self.assertEqual(s.reported_version(db, name, 42, "time-1"), "0.5.0.dev1")
        self.assertIsNone(s.reported_version(db, name, 43, "time-1"))
        self.assertIsNone(s.reported_version(db, name, 42, "time-2"))


    def test_status_uses_metadata_and_verified_worker_report(self):
        from tradeplans import services
        from contextlib import nullcontext
        from types import SimpleNamespace
        db = self.root / "positions.sqlite3"
        name = s.pool_prefix(db) + "0001"
        s.worker_report(db, name, 42, "start", "0.5.0.dev1")
        image = s.image_prefix(self.root / "python.exe", self.pointer, name) + " cGF5bG9hZA=="
        fake = SimpleNamespace(query_definition=MagicMock(return_value=(None, None, None, image)))
        with (patch.dict(sys.modules, {"tradeplans.windows_service": fake}),
              patch.dict(__import__("os").environ, {s.POINTER_ENV: str(self.pointer)}),
              patch.object(services.database, "default_db_path", return_value=db),
              patch("importlib.metadata.version", return_value="0.5.0.dev0"),
              patch.object(services.pool, "enabled", return_value=True),
              patch.object(services.pool, "lock", side_effect=nullcontext),
              patch.object(services.pool, "inventory", return_value={name: "RUNNING"}),
              patch.object(services.native, "pid", return_value=42),
              patch.object(services.native, "process_start", return_value="start")):
            response = services.strategy_version()
            self.assertEqual(response.code, "OK")
            self.assertEqual(response.records[0]["running_version"], "0.5.0.dev1")
            self.assertEqual(response.records[0]["version_status"], "MATCH")
            with patch.object(services.native, "process_start", return_value="different"):
                self.assertEqual(services.strategy_version().records[0]["version_status"], "UNVERIFIED")


class ActivationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.releases = root / "releases"
        self.inbox = root / "incoming"
        self.inbox.mkdir()
        self.releases.mkdir()
        self.pointer = self.releases / "current"
        install_fake(self.releases / "baseline", "0.5.0.dev0")
        self.pointer.write_text("baseline\n", encoding="ascii")
        self.db = root / "positions.sqlite3"
        self.db.touch()
        self.base = root / "python.exe"
        self.base.touch()
        self.uv = root / "uv.exe"
        self.uv.touch()
        self.gh = FakeGitHub()
        self.release = self.gh.release
        # Notification contains no trusted executable data, only its name.
        (self.inbox / self.release.directory).mkdir()
        self.snapshot = MagicMock(return_value=True)
        self.prepare = MagicMock(side_effect=self.make_candidate)

    def make_candidate(self, gh, run_id, attempt, **kwargs):
        root = self.releases / self.release.directory
        if not root.exists():
            install_fake(root, self.release.version)
            (root / "ready.json").write_text(json.dumps(a.identity(self.release)), encoding="utf-8")
        return a.identity(self.release), "prepared"

    def activate(self):
        return a.activate_next(self.gh, releases=self.releases, inbox=self.inbox, db=self.db,
                               base_python=self.base, uv=self.uv, snapshot=self.snapshot,
                               prepare_candidate=self.prepare)

    def test_switch_once_and_no_restart(self):
        self.assertEqual(self.activate()["state"], "activated")
        self.assertEqual(self.pointer.read_text().strip(), self.release.directory)
        self.assertEqual(self.activate()["state"], "idle")
        self.prepare.assert_called_once()
        self.assertEqual(self.snapshot.call_count, 2)

    def test_running_worker_defers_preparation(self):
        self.snapshot.return_value = False
        self.assertEqual(self.activate()["state"], "deferred")
        self.assertEqual(self.pointer.read_text().strip(), "baseline")
        self.prepare.assert_not_called()

    def test_worker_started_during_preparation_defers_cutover(self):
        self.snapshot.side_effect = [True, False, True, True]
        self.assertEqual(self.activate()["state"], "deferred")
        self.assertEqual(self.pointer.read_text().strip(), "baseline")
        self.assertEqual(self.activate()["state"], "activated")

    def test_prepare_failure_is_not_retried(self):
        self.prepare.side_effect = ValueError("bad candidate")
        with self.assertRaises(ValueError):
            self.activate()
        self.assertEqual(self.pointer.read_text().strip(), "baseline")
        self.assertEqual(self.activate()["state"], "idle")
        self.prepare.assert_called_once()

    def test_untrusted_release_notification_skipped(self):
        self.gh.data[f"releases/tags/{self.release.tag}"]["immutable"] = False
        self.assertEqual(self.activate()["state"], "idle")
        self.prepare.assert_not_called()

    def test_pool_lock_blocks_activation(self):
        with s.pool_lock(self.db):
            self.assertEqual(self.activate()["state"], "deferred")
        self.prepare.assert_not_called()

    def test_snapshot_validates_exact_read_only_service_definition(self):
        name = s.pool_prefix(self.db) + "0001"
        fake = MagicMock()
        fake.SC_MANAGER_CONNECT = 1
        fake.SC_MANAGER_ENUMERATE_SERVICE = 4
        fake.SERVICE_QUERY_CONFIG = 1
        fake.SERVICE_WIN32_OWN_PROCESS = 16
        fake.SERVICE_DEMAND_START = 3
        fake.SERVICE_STOPPED = 1
        fake.EnumServicesStatusEx.return_value = [{"ServiceName": name, "CurrentState": 1},
                                                  {"ServiceName": "unrelated", "CurrentState": 4}]
        settings = {"TRADEPLANS_DB_PATH": str(self.db), s.POINTER_ENV: str(self.pointer)}
        payload = base64.urlsafe_b64encode(json.dumps(["sid", settings]).encode()).decode()
        image = s.image_prefix(self.base, self.pointer, name) + " " + payload
        fake.QueryServiceConfig.return_value = (16, 3, 1, image)
        with patch.dict(sys.modules, {"win32service": fake}):
            self.assertTrue(a.snapshot_services(self.db, self.pointer, self.base))
            self.assertEqual(fake.OpenService.call_args.args[2], fake.SERVICE_QUERY_CONFIG)
            fake.QueryServiceConfig.return_value = (16, 3, 1, image + " bad")
            with self.assertRaises(ValueError):
                a.snapshot_services(self.db, self.pointer, self.base)
            fake.StartService.assert_not_called()
            fake.ControlService.assert_not_called()
            fake.ChangeServiceConfig.assert_not_called()

    def test_failed_switch_preserves_and_records_failure(self):
        with patch.object(s, "select_release", side_effect=OSError("denied")):
            with self.assertRaises(OSError):
                self.activate()
        self.assertEqual(self.pointer.read_text().strip(), "baseline")
        self.assertEqual(self.activate()["state"], "idle")


if __name__ == "__main__":
    unittest.main()
