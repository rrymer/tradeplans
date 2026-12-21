"""Local deployment queue. Only the MCP and integrator identities have directory access."""
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from uuid import uuid4

from tradeplans import strategy_release as selector
from tradeplans.locks import file_lock
from tradeplans_deploy import activation, delivery
from . import wheel
from .wheel import check, Refused

ENV = "TRADEPLANS_DEPLOYMENT_DIR"
PUBLIC = ("id AS request_id, action, tag, state, detail, filename, digest, manifest_hash, "
          "created, expires, claimed, finished")
DDL = """
CREATE TABLE IF NOT EXISTS requests(
 id TEXT PRIMARY KEY, action TEXT NOT NULL, tag TEXT NOT NULL, state TEXT NOT NULL,
 detail TEXT, filename TEXT, digest TEXT, manifest TEXT, manifest_hash TEXT,
 target TEXT NOT NULL, previous TEXT NOT NULL, tree_hash TEXT,
 created INTEGER NOT NULL, expires INTEGER NOT NULL, claimed INTEGER, finished INTEGER);
CREATE UNIQUE INDEX IF NOT EXISTS single_operation ON requests((1))
 WHERE state IN ('QUEUED','CLAIMED');
CREATE TABLE IF NOT EXISTS environment(home TEXT PRIMARY KEY);
"""


class Bridge:
    def __init__(self, home, private):
        self.home = delivery.safe_path(home)
        self.private = delivery.safe_path(private)
        self.pointer = self.home / "releases" / "current"
        self.db = self.home / "positions.sqlite3"
        self.guard = self.pointer.parent / "deployment.guard"
        check(self.home.name.upper() == "UAT" and self.private.is_dir()
              and not self.private.is_relative_to(self.home)
              and not self.home.is_relative_to(self.private), "INVALID_LOCATION")
        self.queue = self.private / "deployment.sqlite3"

    @contextmanager
    def transaction(self, *, init=False):
        if not init or self.queue.exists():
            delivery.safe_path(self.queue)
        conn = sqlite3.connect(self.queue.as_uri() + ("?mode=rwc" if init else "?mode=rw"), uri=True)
        conn.row_factory = sqlite3.Row
        try:
            if init:
                conn.executescript(DDL)
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if init and not conn.execute("SELECT 1 FROM environment").fetchone():
                    conn.execute("INSERT INTO environment VALUES (?)", (str(self.home),))
                check(conn.execute("SELECT home FROM environment").fetchone()[0] == str(self.home),
                      "ENVIRONMENT_MISMATCH")
                yield conn
        finally:
            conn.close()

    def selected(self):
        return selector.current_packages(self.pointer).parents[2].name

    def status(self, request_id=None):
        with self.transaction() as conn:
            rows = conn.execute(f"SELECT {PUBLIC} FROM requests WHERE ? IS NULL OR id=? "
                                "ORDER BY rowid DESC LIMIT 20", (request_id, request_id))
            results = [dict(row) for row in rows]
            for result in results:
                if result["state"] == "QUEUED" and result["expires"] <= time.time():
                    result["state"] = "EXPIRED"
        return {"selected_version": selector.package_version(selector.current_packages(self.pointer)),
                "requests": results}

    @staticmethod
    def expire(conn, now):
        conn.execute("UPDATE requests SET state='EXPIRED',manifest=NULL,finished=? "
                     "WHERE state='QUEUED' AND (expires<=? OR created>?)", (now, now, now))

    def submit(self, action, tag, filename=None, digest=None, manifest=None):
        request = uuid4().hex
        check(action in ("prepare", "deploy", "rollback"), "UNKNOWN_ACTION")
        check(len(tag) <= 48 and tag.isascii() and delivery.TAG.fullmatch(tag), "INVALID_TAG")
        encoded = manifest_hash = tree = None
        if action == "prepare":
            wheel.validate(tag, filename, digest)
            encoded = json.dumps(wheel.manifest(manifest), separators=(",", ":"))
            manifest_hash = sha256(encoded.encode()).hexdigest()
            # Preserve the existing SCM selector grammar, with a unique local attempt.
            bundle = filename.partition("/")[0]
            target = bundle.rpartition("-attempt-")[0] + "-attempt-" + str(int(request, 16))
        with self.transaction() as conn:
            now = int(time.time())
            self.expire(conn, now)
            check(not conn.execute("SELECT 1 FROM requests WHERE state IN ('QUEUED','CLAIMED')").fetchone(),
                  "BUSY")
            previous = self.selected()
            if action == "prepare":
                old = conn.execute("SELECT digest FROM requests WHERE tag=? AND action='prepare' "
                                   "AND state='READY_TO_DEPLOY' LIMIT 1", (tag,)).fetchone()
                check(not old or old[0] == digest, "TAG_DIGEST_CHANGED")
            else:
                if action == "deploy":
                    row = conn.execute("SELECT * FROM requests WHERE action='prepare' AND tag=? "
                                       "ORDER BY rowid DESC LIMIT 1", (tag,)).fetchone()
                    check(row and row["state"] == "READY_TO_DEPLOY", "NOT_READY")
                    check(row["previous"] == previous, "SELECTOR_CHANGED")
                    check(not conn.execute("SELECT 1 FROM requests WHERE target=? AND state='DEPLOYED'",
                                           (row["target"],)).fetchone(), "USE_ROLLBACK")
                else:
                    row = conn.execute("SELECT * FROM requests WHERE state='DEPLOYED' AND tag=? "
                                       "ORDER BY rowid DESC LIMIT 1", (tag,)).fetchone()
                    check(row, "NEVER_DEPLOYED")
                target, digest, tree = row["target"], row["digest"], row["tree_hash"]
                check(target != previous, "ALREADY_SELECTED")
                # Caller holds the worker pool lock and verified no assignments.
                selector.atomic_text(self.guard, request)
            conn.execute("""INSERT INTO requests(id,action,tag,state,filename,digest,manifest,
                manifest_hash,target,previous,tree_hash,created,expires)
                VALUES(?,?,?,'QUEUED',?,?,?,?,?,?,?,?,?)""",
                         (request, action, tag, filename, digest, encoded, manifest_hash,
                          target, previous, tree, now, now + 60))
        return {"request_id": request, "state": "QUEUED", "tag": tag}

    def claim(self):
        with self.transaction() as conn:
            now = int(time.time())
            self.expire(conn, now)
            row = conn.execute("SELECT * FROM requests WHERE state='QUEUED'").fetchone()
            if not row:
                return None
            conn.execute("UPDATE requests SET state='CLAIMED', claimed=?, manifest=NULL WHERE id=?",
                         (now, row["id"]))
            return dict(row)

    def finish(self, job, state, detail=None, tree=None):
        with self.transaction() as conn:
            conn.execute("""UPDATE requests SET state=?,detail=?,finished=?,tree_hash=COALESCE(?,tree_hash)
                            WHERE id=? AND state='CLAIMED'""",
                         (state, detail, int(time.time()), tree, job["id"]))

    def reconcile(self):
        # Single service instance only. The selector survives a crash after os.replace.
        with self.transaction(init=True) as conn:
            row = conn.execute("SELECT * FROM requests WHERE state='CLAIMED'").fetchone()
        if row:
            switched = row["action"] != "prepare" and self.selected() == row["target"]
            self.finish(row, "DEPLOYED" if switched else "FAILED", "RECOVERED" if switched else "INTERRUPTED")
        if self.selected() == "baseline":
            packages = selector.current_packages(self.pointer)
            with self.transaction() as conn:
                empty = not conn.execute("SELECT 1 FROM requests WHERE target='baseline'").fetchone()
            if empty:
                tree = wheel.fingerprint(packages)
                version = selector.package_version(packages)
                with self.transaction() as conn:
                    conn.execute("""INSERT INTO requests(id,action,tag,state,target,previous,tree_hash,created,expires)
                        VALUES('baseline','bootstrap',?,'DEPLOYED','baseline','baseline',?,?,0)""",
                                 ("v" + version, tree, int(time.time())))

    def switch(self, job):
        candidate = self.pointer.parent / job["target"]
        packages = delivery.safe_path(candidate / selector.PACKAGES)
        check(wheel.fingerprint(packages) == job["tree_hash"], "TREE_CHANGED")
        check(selector.package_version(packages) == job["tag"][1:], "VERSION_MISMATCH")
        with selector.pool_lock(self.db, timeout=0):
            check(self.selected() == job["previous"], "SELECTOR_CHANGED")
            check(self.guard.is_file() and self.guard.read_text(encoding="ascii") == job["id"], "POOL_CHANGED")
            active = selector.current_packages(self.pointer)
            check(activation.schema_version(active) == activation.schema_version(packages), "SCHEMA_MISMATCH")
            check(activation.snapshot_services(self.db, self.pointer, Path(sys._base_executable)), "POOL_BUSY")
            selector.select_release(self.pointer, candidate)

    def tick(self):
        job = self.claim()
        if not job:
            return
        try:
            if job["action"] == "prepare":
                active = selector.current_packages(self.pointer)
                check(activation.version_key(job["tag"][1:]) >
                      activation.version_key(selector.package_version(active)), "NOT_NEWER")
                tree = wheel.install(self.home, self.private, job, active)
            else:
                self.switch(job)
        except Exception as exc:
            self.finish(job, "FAILED", str(exc) if isinstance(exc, Refused) else "INTEGRATION_ERROR")
            return
        if job["action"] == "prepare":
            self.finish(job, "READY_TO_DEPLOY", tree=tree)
        else:
            self.finish(job, "DEPLOYED")

    def serve(self, stop, ready):
        with file_lock(self.private / "integrator.lock"):
            self.reconcile()
            ready()
            while not stop.is_set():
                self.tick()
                stop.wait(2)


def invoke(action, **args):
    from tradeplans.store.database import default_db_path
    from tradeplans.services import pool
    try:
        db = default_db_path().resolve()
        bridge = Bridge(db.parent, os.environ[ENV])
        check(db == bridge.db and selector.configured_pointer() == bridge.pointer, "ENVIRONMENT_MISMATCH")
        if action == "status":
            return bridge.status(**args)
        if action == "prepare":
            result = bridge.submit(action, **args)
            # A slow service can still claim until expiry. Never resubmit on timeout.
            for _ in range(20):
                time.sleep(0.25)
                row = bridge.status(result["request_id"])["requests"][0]
                if row["state"] != "QUEUED":
                    return row
            return result
        with pool.lock():
            slots = list(pool.slots())
            check(slots and all(slot["available"] for slot in slots), "POOL_BUSY")
            return bridge.submit(action, **args)
    except Refused as exc:
        return {"error": str(exc)}
    except Exception:
        return {"error": "BRIDGE_UNAVAILABLE"}
