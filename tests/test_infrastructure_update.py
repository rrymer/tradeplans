"""Infrastructure operations without real SCM, vault, package or strategy changes."""
import importlib.util
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from tradeplans_deploy.mcp import service_config

script = Path(__file__).resolve().parents[1] / "deploy/windows/update_infrastructure.py"
spec = importlib.util.spec_from_file_location("update_infrastructure", script)
updater = importlib.util.module_from_spec(spec)
spec.loader.exec_module(updater)


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "infra.json"
        self.settings = {key: str(self.root / key) for key in updater.KEYS}
        self.settings.update(SCHWAB_KEYCHAIN_ACCOUNT="uat", SCHWAB_REDIRECT_URI="https://127.0.0.1/callback")

    def test_exact_environment(self):
        with patch.dict(os.environ):
            self.path.write_text(json.dumps(self.settings), encoding="utf-8")
            self.assertEqual(updater.configure(self.path), self.settings)
            self.assertEqual(os.environ["SCHWAB_KEYCHAIN_ACCOUNT"], "uat")
            for extra in ({"PATH": "bad"}, {"SCHWAB_CLIENT_SECRET": "bad"},
                          {"TRADEPLANS_DB_PATH": "relative"}, {"SCHWAB_KEYCHAIN_ACCOUNT": ""}):
                self.path.write_text(json.dumps(self.settings | extra), encoding="utf-8")
                with self.assertRaises(ValueError):
                    updater.configure(self.path)

    def test_cli_export_only(self):
        import tradeplans
        from tradeplans.cli import dispatcher
        from tradeplans import conf
        scm = Mock()
        with patch("tradeplans.cli.parser.version", return_value="test"), \
             patch.object(tradeplans, "windows_service", scm, create=True), \
             patch.object(service_config, "settings_for_mcp", return_value=self.settings), \
             patch.object(service_config, "service_name", return_value="mcp"), \
             patch.object(conf, "ensure_config_file") as init:
            payload = service_config.encode("owner", 8000, True)
            scm.query_definition.return_value = (0, 0, 0, "launcher " + payload)
            with patch.object(service_config, "sys", Mock(platform="win32")):
                self.assertEqual(dispatcher.main(["init", "--infrastructure", str(self.path)]), 0)
                with self.assertRaises(FileExistsError):
                    service_config.export_settings(self.path)
            self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), self.settings)
            init.assert_not_called()
            scm.verify_owner.assert_called_with(scm.query_definition.return_value, "owner")

    def test_digest_failure(self):
        source = self.root / "tradeplans-1.0.0-py3-none-any.whl"
        source.write_bytes(b"wrong artifact")
        # Windows TEMP may use an 8.3 alias. Match the file handle's canonical path
        # so this test reaches the digest check with all source protections enabled.
        source = source.resolve(strict=True)
        with self.assertRaisesRegex(ValueError, "DIGEST_MISMATCH"):
            updater.stage(source, "0"*64, self.root / "stage")

    def test_schema_guard(self):
        old = self.root / "old.whl"
        new = self.root / "new.whl"
        with ZipFile(old, "w") as z:
            z.writestr("tradeplans/store/schema/schema.sql", "old")
        with ZipFile(new, "w") as z:
            z.writestr("tradeplans/store/schema/schema.sql", "new")
        with patch("tradeplans_deploy.integrator.wheel.generate", return_value=[]):
            with self.assertRaisesRegex(ValueError, "Schema change"):
                updater.verify_pair(new, old)


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.states = dict(runner="STOPPED", integrator="RUNNING", mcp="RUNNING", tunnel="RUNNING")
        self.current = self.states.copy()
        self.events = []
        self.enterContext(patch.object(updater, "service", side_effect=self.service))
        self.idle = self.enterContext(patch.object(updater, "check_idle"))
        self.replace = Mock(side_effect=lambda: self.events.append("install"))
        self.restore = Mock(side_effect=lambda: self.events.append("rollback"))

    def service(self, name, action):
        if action == "status":
            return {"state": self.current[name]}
        self.events.append(action + " " + name)
        self.current[name] = {"start": "RUNNING", "stop": "STOPPED"}[action]

    def test_order_and_stopped_service(self):
        updater.update(self.states, self.replace, self.restore)
        self.assertEqual(self.events, ["stop tunnel", "stop mcp", "stop integrator", "install",
                                       "start integrator", "start mcp", "start tunnel"])
        self.assertEqual(self.current, self.states)
        self.restore.assert_not_called()

    def test_activity_after_stop(self):
        self.idle.side_effect = ValueError("busy")
        with self.assertRaisesRegex(ValueError, "busy"):
            updater.update(self.states, self.replace, self.restore)
        self.replace.assert_not_called()
        self.restore.assert_not_called()
        self.assertEqual(self.current, self.states)

    def test_failed_install_rolls_back(self):
        self.replace.side_effect = RuntimeError("install failed")
        with self.assertRaisesRegex(RuntimeError, "install failed"):
            updater.update(self.states, self.replace, self.restore)
        self.restore.assert_called_once()
        self.assertEqual(self.current, self.states)

    def test_failed_start_rolls_back(self):
        def fail_once(name, action):
            if name == "mcp" and action == "start" and "rollback" not in self.events:
                raise RuntimeError("startup failed")
            return self.service(name, action)
        with patch.object(updater, "service", side_effect=fail_once):
            with self.assertRaisesRegex(RuntimeError, "startup failed"):
                updater.update(self.states, self.replace, self.restore)
        self.restore.assert_called_once()
        self.assertEqual(self.current, self.states)


class InventoryTests(unittest.TestCase):
    def test_shared_and_separate_runner_and_mismatched_environment(self):
        import tradeplans
        from tradeplans_deploy.integrator import config as integrator
        from tradeplans_deploy.tunnel import config as tunnel
        from tradeplans_deploy.runner import config as runner
        from tradeplans_deploy import mcp

        name = "tradeplans-mcp-" + "0" * 24
        tunnel_name = tunnel.service_name(name)
        settings = {"SCHWAB_KEYCHAIN_ACCOUNT": "uat"}
        root = Path.cwd()
        pair = [str(root), str(root / "activation")]
        images = {
            name: "mcp",
            tunnel_name: tunnel.image(tunnel.encode("sid", name, 8000, root / "exe",
                                                    root / "profile", 8001, "info")),
            integrator.SERVICE_NAME: integrator.image(integrator.encode("sid", pair)),
            runner.SERVICE_NAME: runner.image(runner.encode("sid", root)),
        }
        scm, windows = Mock(), Mock()
        scm.query_definition.side_effect = lambda key: (0, 0, 0, images[key], 0, 0, [name])
        windows.verify_definition.return_value = 8000
        with patch.object(tradeplans, "windows_service", scm, create=True), \
             patch.object(mcp, "windows", windows, create=True), \
             patch.object(service_config, "service_name", return_value=name), \
             patch.object(service_config, "settings_for_mcp", return_value=settings), \
             patch.object(integrator, "integrator_directory", return_value=pair), \
             patch.object(updater, "service", return_value={"state": "RUNNING"}):
            self.assertEqual(list(updater.inventory(settings)), ["runner", "integrator", "mcp", "tunnel"])
            images[runner.SERVICE_NAME] = "other-venv runner"
            self.assertNotIn("runner", updater.inventory(settings))
            with self.assertRaisesRegex(ValueError, "effective MCP"):
                updater.inventory({})
            images[tunnel_name] = "unexpected " + images[tunnel_name]
            with self.assertRaisesRegex(ValueError, "tunnel installation"):
                updater.inventory(settings)
