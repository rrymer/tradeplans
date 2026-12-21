"""Offline integration and failure-path tests, no service or broker access."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from tradeplans import strategy_release as selector
from tradeplans_deploy.integrator import bridge, config, wheel


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        home = root / "UAT"
        private = root / "private"
        private.mkdir()
        self.bundle = home / "incoming" / "release-42-run-4-attempt-1"
        self.bundle.mkdir(parents=True)
        (home / ".locks").mkdir()
        self.b = bridge.Bridge(home, private)
        self.baseline = self.b.pointer.parent / "baseline" / selector.PACKAGES
        self.schema = "tradeplans/store/database.py"
        module = self.baseline / self.schema
        module.parent.mkdir(parents=True)
        module.write_text("SCHEMA_VERSION = 8")
        info = self.baseline / "tradeplans-0.5.0.dev2.dist-info"
        info.mkdir()
        (info / "METADATA").write_text("Name: tradeplans\nVersion: 0.5.0.dev2\n")
        (self.baseline / "dependency.py").write_text("raise Exception()")
        self.b.pointer.write_text("baseline")
        self.b.reconcile()
        self.tag = "v0.5.0.dev3"
        self.file = self.bundle / "tradeplans-0.5.0.dev3-py3-none-any.whl"
        self.build()
        self.snapshot = self.enterContext(patch.object(bridge.activation, "snapshot_services", return_value=True))

    def build(self, schema=8, extra=None):
        with ZipFile(self.file, "w") as z:
            z.writestr(self.schema, f"SCHEMA_VERSION = {schema}\nraise Exception()")
            z.writestr("tradeplans/__init__.py", "raise Exception()")
            if extra:
                z.writestr(extra, "")
            prefix = "tradeplans-0.5.0.dev3.dist-info/"
            z.writestr(prefix + "METADATA", "Name: tradeplans\nVersion: 0.5.0.dev3\n")
            z.writestr(prefix + "WHEEL", "Root-Is-Purelib: true\nTag: py3-none-any\n")
            for key in ("RECORD", "entry_points.txt"):
                z.writestr(prefix + key, "")
        self.args = dict(filename=self.bundle.name + "/" + self.file.name,
                         digest=sha256(self.file.read_bytes()).hexdigest(),
                         manifest=["tradeplans/__init__.py", self.schema])

    def prepare(self):
        return self.b.submit("prepare", self.tag, **self.args)["request_id"]

    def run_job(self, action="prepare", tag=None):
        job = self.prepare() if action == "prepare" else self.b.submit(action, tag or self.tag)["request_id"]
        self.b.tick()
        return self.b.status(job)["requests"][0]

    def test_split_and_rollback(self):
        self.assertEqual(wheel.generate(self.file), self.args["manifest"])
        self.assertEqual(self.run_job()["state"], "READY_TO_DEPLOY")
        self.b.tick()
        self.assertEqual(self.b.selected(), "baseline")
        self.assertEqual(self.run_job("deploy")["state"], "DEPLOYED")
        self.assertEqual(self.b.status()["selected_version"], self.tag[1:])
        self.assertTrue((selector.current_packages(self.b.pointer) / "dependency.py").exists())
        self.assertEqual(self.run_job("rollback", "v0.5.0.dev2")["state"], "DEPLOYED")
        self.assertEqual(self.b.selected(), "baseline")

    def test_concurrent_claim_consumes_once(self):
        self.prepare()
        with self.assertRaises(wheel.Refused):
            self.prepare()
        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(sum(x is not None for x in pool.map(lambda _: self.b.claim(), range(4))), 1)
        with self.b.transaction() as c:
            self.assertIsNone(c.execute("SELECT manifest FROM requests WHERE action='prepare'").fetchone()[0])
        self.b.reconcile()
        self.assertEqual(self.b.status()["requests"][0]["detail"], "INTERRUPTED")
        self.assertEqual(self.run_job()["state"], "READY_TO_DEPLOY")

    def test_expired_request_never_reads_wheel(self):
        with patch.object(bridge.time, "time", return_value=100):
            job = self.prepare()
        with patch.object(bridge.time, "time", return_value=160):
            self.b.tick()
        self.assertEqual(self.b.status(job)["requests"][0]["state"], "EXPIRED")
        self.assertFalse((self.b.private / job).exists())

    def test_manifest_retry_and_schema(self):
        self.args["manifest"] = [self.schema]
        self.assertEqual(self.run_job()["detail"], "MANIFEST_MISMATCH")
        self.build(9)
        self.assertEqual(self.run_job()["detail"], "SCHEMA_MISMATCH")
        self.build()
        self.assertEqual(self.run_job()["state"], "READY_TO_DEPLOY")

    def test_corruption_before_parse(self):
        self.file.write_bytes(b"not a zip")
        self.assertEqual(self.run_job()["detail"], "DIGEST_MISMATCH")
        with self.assertRaises(wheel.Refused):
            self.b.submit("deploy", self.tag)

    def test_paths(self):
        for path in ("../run", "tradeplans/CON.py", "tradeplans/extra:stream", "tradeplans/x.pth",
                     "tradeplans/a\\b", "tradeplans/__INIT__.py"):
            self.build(extra=path)
            self.assertEqual(self.run_job()["state"], "FAILED")
        self.args["filename"] = "../" + self.file.name
        with self.assertRaises(wheel.Refused):
            self.prepare()

    def test_tree_tamper_and_unknown_rollback(self):
        self.run_job()
        with self.assertRaises(wheel.Refused):
            self.b.submit("rollback", self.tag)
        next(self.b.pointer.parent.glob("release-*/venv/Lib/site-packages/dependency.py")).write_text("changed")
        self.assertEqual(self.run_job("deploy")["detail"], "TREE_CHANGED")
        self.assertEqual(self.b.selected(), "baseline")

    def test_pool_busy_or_new_assignment(self):
        self.run_job()
        self.snapshot.return_value = False
        self.assertEqual(self.run_job("deploy")["detail"], "POOL_BUSY")
        self.snapshot.return_value = True
        self.b.submit("deploy", self.tag)
        self.b.guard.unlink()
        self.b.tick()
        self.assertEqual(self.b.selected(), "baseline")

    def test_crash_after_selector(self):
        self.run_job()
        self.b.submit("deploy", self.tag)
        self.b.switch(self.b.claim())
        self.b.reconcile()
        self.assertEqual(self.b.status()["requests"][0]["state"], "DEPLOYED")

    def test_config_roundtrip(self):
        paths = [str(self.b.home), str(self.b.private)]
        self.assertEqual(config.decode(config.encode("sid", paths)), ("sid", paths))
        with self.assertRaises(wheel.Refused):
            bridge.Bridge(self.b.home, self.bundle)

    def test_mcp_roundtrip(self):
        import asyncio
        import os
        from importlib.util import find_spec
        if not find_spec("mcp"):
            self.skipTest("MCP extra required")
        from mcp import Client
        from tradeplans_deploy.mcp.server import server
        from tradeplans.services import pool
        from tradeplans.store import database

        async def exercise():
            async with Client(server) as client:
                data = {"tag": self.tag, "filename": self.args["filename"],
                        "sha256": self.args["digest"], "manifest": self.args["manifest"]}
                with patch.object(bridge.time, "sleep", side_effect=lambda _: self.b.tick()):
                    result = await client.call_tool("approve_release", data)
                self.assertEqual(result.structured_content["state"], "READY_TO_DEPLOY")
                with patch.object(pool, "slots", return_value=[{"available": False}]):
                    busy = await client.call_tool("deploy_release", {"tag": self.tag})
                    self.assertEqual(busy.structured_content["error"], "POOL_BUSY")
                for name, args in [("deploy_release", {"tag": self.tag}), ("rollback", {"version": "0.5.0.dev2"})]:
                    result = await client.call_tool(name, args)
                    self.b.tick()
                    response = await client.call_tool("release_status", {"request_id": result.structured_content["request_id"]})
                    self.assertEqual(response.structured_content["requests"][0]["state"], "DEPLOYED")

        with (patch.dict(os.environ, {bridge.ENV: str(self.b.private), selector.POINTER_ENV: str(self.b.pointer)}),
              patch.object(database, "default_db_path", return_value=self.b.db),
              patch.object(pool, "slots", return_value=[{"available": True}])):
            asyncio.run(exercise())
