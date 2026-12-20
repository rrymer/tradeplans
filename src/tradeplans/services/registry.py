"""Short SQLite transactions shared by the controller and native worker."""
from contextlib import closing
from datetime import datetime, timezone
from uuid import uuid4
import json

from tradeplans.store.database import connect


def now():
    return datetime.now(timezone.utc).isoformat()


def rows(where="current=1", args=()):
    with closing(connect()) as db:
        records = [dict(r) for r in db.execute(
            f"SELECT * FROM strategy_service WHERE {where} ORDER BY updated_at DESC", args)]
    for row in records:
        if row["last_observation"] is not None:
            row["last_observation"] = json.loads(row["last_observation"])
    return records


def observe(instance_id, observation):
    """Keep the latest preview without invalidating concurrent lifecycle transitions."""
    payload = json.dumps(dict(observation, observed_at=now()), allow_nan=False)
    with closing(connect()) as db, db:
        db.execute("""UPDATE strategy_service SET last_observation=?
                      WHERE instance_id=? AND current=1 AND passive=1 AND state='RUNNING'""",
                   (payload, instance_id))


def current(strategy_id):
    return next(iter(rows("current=1 AND strategy_id=?", (strategy_id,))), None)


def instance(instance_id):
    return next(iter(rows("instance_id=?", (instance_id,))), None)


def register(strategy_id, path, digest, name, *, installed=False):
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM strategy_service WHERE current=1 AND service_name=?", (name,)).fetchone():
            raise ValueError("Service already assigned")
        db.execute("""INSERT INTO strategy_service
            (service_id,strategy_id,file_path,definition_hash,service_name,current,state,installed_at,updated_at)
            VALUES (?,?,?,?,?,1,?,?,?)""",
                   (str(uuid4()), strategy_id, str(path), digest, name, "INSTALLED" if installed else "INSTALLING", now(), now()))


def transition(row, state, **fields):
    """Stale callbacks cannot advance another worker or undo a stop request."""
    fields.update(state=state, updated_at=now())
    assignments = ", ".join(f"{key}=?" for key in fields)
    with closing(connect()) as db, db:
        result = db.execute(f"""UPDATE strategy_service SET {assignments}
            WHERE service_id=? AND current=1 AND state=? AND updated_at=?""",
                            (*fields.values(), row["service_id"], row["state"], row["updated_at"]))
        return result.rowcount == 1


def prepare(row, submit, resume, *, passive=False):
    with closing(connect()) as db, db:
        if resume:
            db.execute("UPDATE strategy_service SET current=0 WHERE strategy_id=? AND current=1",
                       (row["strategy_id"],))
            db.execute("""UPDATE strategy_service SET current=1,state='STARTING',resuming=1,
                pid=NULL,process_started_at=NULL,exit_detail=NULL,updated_at=?
                WHERE service_id=?""", (now(), row["service_id"]))
        else:
            db.execute("UPDATE strategy_service SET current=0 WHERE service_id=?", (row["service_id"],))
            db.execute("""INSERT INTO strategy_service
                (service_id,strategy_id,file_path,definition_hash,service_name,current,
                 instance_id,submit,passive,state,installed_at,updated_at)
                VALUES (?,?,?,?,?,1,?,?,?,'STARTING',?,?)""",
                       (str(uuid4()), row["strategy_id"], row["file_path"], row["definition_hash"],
                        row["service_name"], str(uuid4()), submit, passive, row["installed_at"], now()))
    return current(row["strategy_id"])


def exposed(strategy_id, excluding=None):
    with closing(connect()) as db:
        return bool(db.execute("""SELECT 1 FROM strategy_service s WHERE strategy_id=? AND
            instance_id IS NOT ? AND (EXISTS (SELECT 1 FROM action_invocation a WHERE a.instance_id=s.instance_id AND resolved=0)
             OR EXISTS (SELECT 1 FROM strategy_owned_leg l WHERE l.instance_id=s.instance_id AND quantity<>0))
            LIMIT 1""", (strategy_id, excluding)).fetchone())
