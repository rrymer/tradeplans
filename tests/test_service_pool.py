"""Dedicated Windows slots, using a temporary registry and no service writes."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from tradeplans import conf, services
from tradeplans.cli.main import main
from tradeplans.cli.parser import build_parser
from tradeplans.services import native, pool, registry
from tradeplans.store import database
from tradeplans.strategy.scaffold import initialize_strategy


class PoolTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(conf, "DB_PATH", str(self.root / "test.db")))
        self.enterContext(patch.object(conf, "ISOLATED_ENVIRONMENT", True))
        self.enterContext(patch.object(conf, "ensure_config_file"))
        database.initialize()
        self.yaml = initialize_strategy(self.root / "example.yaml").read_text()
        self.one, self.two = pool.prefix() + "0001", pool.prefix() + "0002"
        self.states = {self.one: "STOPPED"}
        self.enterContext(patch.object(pool, "enabled", return_value=True))
        self.enterContext(patch.object(pool, "inventory", return_value=self.states))
        for fn in ("install", "remove", "start"):
            self.enterContext(patch.object(native, fn, side_effect=AssertionError(fn)))

    def install(self, key="example"):
        return services.install_strategy(strategy_yaml=self.yaml.replace("example", key))

    def test_stopped_remains_dedicated_and_removal_releases(self):
        row = self.install().records[0]
        self.assertEqual(row["service_name"], self.one)
        instance = registry.prepare(row, True, False)
        registry.transition(instance, "STOPPED")
        self.assertEqual(self.install("other").code, "NO_AVAILABLE_SERVICES")
        self.assertFalse((self.root / "strategies/other.yaml").exists())
        self.assertFalse(services.service_status().records[0]["available"])
        self.states[self.one] = "RUNNING"
        self.assertEqual(services.remove_strategy("example").code, "INVALID_STATE")
        self.states[self.one] = "STOPPED"
        self.assertEqual(services.remove_strategy("example").code, "OK")
        self.assertEqual(self.install("other").records[0]["service_name"], self.one)
        self.assertEqual(registry.instance(instance["instance_id"])["strategy_id"], "example")

    def test_assignment_invalidates_pending_cutover(self):
        guard = self.root / "deployment.guard"
        guard.write_text("pending")
        with patch.object(services.pool, "enabled", return_value=True), patch(
                "tradeplans.strategy_release.configured_pointer", return_value=self.root / "current"):
            self.assertEqual(self.install().code, "OK")
        self.assertFalse(guard.exists())

    def test_racing_installers_cannot_share_slot(self):
        with ThreadPoolExecutor(2) as executor:
            codes = [r.code for r in executor.map(self.install, ["alpha", "beta"])]
        self.assertCountEqual(codes, ["OK", "NO_AVAILABLE_SERVICES"])
        self.assertEqual(len(registry.rows()), 1)
        with self.assertRaises(ValueError):
            registry.register("third", "third.yaml", "hash", self.one, installed=True)

    def test_admin_selection_and_missing_assignment(self):
        self.install()
        self.states[self.two] = "RUNNING"
        with self.assertRaises(ValueError):
            pool.select("deprovision", 1)
        self.states[self.two] = "STOPPED"
        self.assertEqual(pool.select("deprovision", 1), [self.two])
        del self.states[self.one]
        self.assertEqual(pool.select("provision", 1), [pool.prefix() + "0003"])
        self.assertEqual(pool.select("repair", None), [self.one, self.two])
        self.assertEqual(services.start_strategy("example", submit=True).code, "INVALID_STATE")
        self.assertEqual(services.remove_strategy("example").code, "INVALID_STATE")
        with self.assertRaises(ValueError):
            pool.select("provision", 0)

    def test_failed_install_retries_only_identical_yaml(self):
        path = self.root / "strategies/example.yaml"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(self.yaml.encode())
        registry.register("example", path, sha256(path.read_bytes()).hexdigest(), native.service_name("example"))
        registry.transition(registry.current("example"), "INSTALL_FAILED", current=0)
        self.assertEqual(services.install_strategy(strategy_yaml=self.yaml + "\n").code, "ALREADY_EXISTS")
        self.assertEqual(self.install().code, "OK")
        self.assertEqual(path.read_bytes(), self.yaml.encode())

    def test_operator_grant_failure_blocks_execution(self):
        import threading
        from unittest.mock import MagicMock
        from tradeplans.services import worker
        row = registry.prepare(self.install().records[0], True, False)
        adapter = MagicMock()
        adapter.grant_process_query.side_effect = PermissionError("private")
        with (patch.dict(sys.modules, {"tradeplans.services.windows": adapter}),
              patch.object(worker, "_session") as session):
            with self.assertRaises(PermissionError):
                worker.execute(row["service_name"], threading.Event(), operator_sid="test-user")
            adapter.grant_process_query.assert_called_once_with("test-user")
            session.assert_not_called()
        failed = registry.instance(row["instance_id"])
        self.assertEqual(failed["state"], "FAILED")
        self.assertIn("process query grant failed", failed["exit_detail"])
        self.assertNotIn("private", failed["exit_detail"])

    def test_cli_and_environment(self):
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(main(["services", "status"]), 0)
        self.assertTrue(json.loads(out.getvalue())["records"][0]["available"])
        with patch.object(conf, "DB_PATH", str(self.root / "other.db")):
            self.assertFalse(pool.owns(self.one))
        for verb in ("provision", "deprovision", "repair"):
            args = build_parser().parse_args(["services", verb] + ([] if verb == "repair" else ["--count", "3"]))
            self.assertEqual(args.service_command, verb)


@unittest.skipUnless(sys.platform == "win32", "Windows SCM adapter")
class WindowsAdapterTests(unittest.TestCase):
    def test_read_only_inventory_and_bootstrap(self):
        from tradeplans.services import windows
        sid, _ = windows._account(None)
        self.assertIsInstance(windows.inventory(pool.prefix()), dict)
        image = windows._image(pool.prefix() + "0001", sid)
        self.assertIn("tradeplans.service_host", image)
        self.assertIn("-I -S", image)

    def test_acl_grant_is_scoped_and_idempotent(self):
        from tradeplans.services import windows as w
        sid, _ = w._account(None)
        descriptor = w.security.SECURITY_DESCRIPTOR()
        descriptor.SetSecurityDescriptorDacl(True, w.security.ACL(), False)
        with (patch.object(w.scm, "QueryServiceObjectSecurity", return_value=descriptor),
              patch.object(w.scm, "SetServiceObjectSecurity") as write):
            w._grant(None, sid)
            w._grant(None, sid)
            write.assert_called_once()
        ace = descriptor.GetSecurityDescriptorDacl().GetAce(0)
        self.assertEqual(ace[1], 0x35)
        self.assertEqual(ace[2], sid)

    def test_process_grant_preserves_dacl_and_only_adds_limited_query(self):
        from tradeplans.services import windows as w
        sid, _ = w._account(None)
        account = w.security.ConvertSidToStringSid(sid)
        acl = w.security.ACL()
        acl.AddAccessAllowedAce(w.security.ACL_REVISION, 1, sid)
        from unittest.mock import MagicMock
        descriptor = MagicMock()
        descriptor.GetSecurityDescriptorDacl.return_value = acl
        with (patch.object(w.security, "GetSecurityInfo", return_value=descriptor),
              patch.object(w.security, "SetSecurityInfo") as write):
            w.grant_process_query(account)
            w.grant_process_query(account)
            write.assert_called_once()
            self.assertEqual(write.call_args.args[1:5], (w.security.SE_KERNEL_OBJECT,
                             w.security.DACL_SECURITY_INFORMATION, None, None))
            self.assertEqual(acl.GetAceCount(), 2)
            self.assertEqual(acl.GetAce(0)[1], 1)
            self.assertEqual(acl.GetAce(1)[1:], (0x1000, sid))
            descriptor.GetSecurityDescriptorDacl.return_value = None
            with self.assertRaises(ValueError):
                w.grant_process_query(account)
            write.assert_called_once()

    def test_real_process_grant_in_disposable_worker(self):
        import subprocess
        code = """
from tradeplans.services import native, windows as w
sid = native.identity()
w.grant_process_query(sid)
handle = w.win32api.GetCurrentProcess()
acl = w.security.GetSecurityInfo(handle, w.security.SE_KERNEL_OBJECT,
    w.security.DACL_SECURITY_INFORMATION).GetSecurityDescriptorDacl()
assert any(ace[0][0] == w.security.ACCESS_ALLOWED_ACE_TYPE and ace[1] & 0x1000
           and w.security.ConvertSidToStringSid(ace[2]) == sid
           for ace in (acl.GetAce(i) for i in range(acl.GetAceCount())))
"""
        subprocess.run([sys.executable, "-c", code], check=True, timeout=30)

    def test_maintenance_with_mock_scm(self):
        import ctypes
        from tradeplans.services import windows as w
        from unittest.mock import MagicMock

        name = pool.prefix() + "0001"
        sid, user = w._account(None)
        base = w._image(name, sid)
        image = base + " " + w.security.ConvertSidToStringSid(sid)
        scm = w.scm
        with (patch.object(ctypes, "windll", MagicMock()),
              patch.object(pool, "lock", return_value=MagicMock()),
              patch.object(pool, "select", return_value=[name]),
              patch.object(w, "_account", return_value=(sid, user)),
              patch.object(w, "_grant") as grant,
              patch.object(w, "getpass", return_value="test-only"),
              patch.object(w.sys, "stdin", MagicMock()),
              patch.object(w.security, "LogonUser"),
              patch.object(w.security, "LookupAccountName", return_value=(sid, "", 1)),
              patch.object(scm, "OpenSCManager"),
              patch.object(scm, "OpenService") as service,
              patch.object(scm, "CreateService") as create,
              patch.object(scm, "CloseServiceHandle"),
              patch.object(scm, "ChangeServiceConfig") as change,
              patch.object(scm, "QueryServiceConfig", return_value=(
                  16, scm.SERVICE_DEMAND_START, 1, image, None, 0, None, user, name)) as query,
              patch.object(scm, "QueryServiceStatus", return_value=(16, scm.SERVICE_STOPPED)),
              patch.object(scm, "DeleteService") as delete):
            service.side_effect = w.pywintypes.error(1060, "OpenService", "absent")
            w.administer("provision", 1, None, None)
            self.assertEqual(create.call_args.args[7], image)
            grant.assert_called_once_with(create.return_value, sid)
            service.side_effect = None
            w.administer("repair", None, None, None)
            self.assertEqual(grant.call_count, 2)
            change.assert_not_called()
            query.return_value = (16, scm.SERVICE_DEMAND_START, 1, base, None, 0, None, user, name)
            w.administer("repair", None, None, None)
            change.assert_called_once()
            self.assertEqual(change.call_args.args[4], image)
            query.return_value = (16, scm.SERVICE_DEMAND_START, 1, base + " extra", None, 0, None, user, name)
            with self.assertRaises(ValueError):
                w.administer("repair", None, None, None)
            change.assert_called_once()
            query.return_value = (16, scm.SERVICE_DEMAND_START, 1, image, None, 0, None, user, name)
            w.administer("deprovision", 1, None, None)
            delete.assert_called_once_with(service.return_value)
