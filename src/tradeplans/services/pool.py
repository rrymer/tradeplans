"""Windows SCM owns capacity. Current registry rows own assignments."""
from hashlib import sha256
import os
import re
import sys

from tradeplans.locks import file_lock, lock_path
from tradeplans.store.database import default_db_path
from . import registry


def enabled():
    return sys.platform == "win32"


def prefix():
    path = os.path.normcase(str(default_db_path().resolve()))
    return "tradeplans-" + sha256(path.encode()).hexdigest()[:24] + "-"


def owns(name):
    return re.fullmatch(re.escape(prefix()) + r"[0-9]{4}", name) is not None


def lock():
    db = default_db_path().resolve()
    return file_lock(lock_path(db.parent / ".locks", "pool", prefix()), timeout=10)


def inventory():
    from .windows import inventory as read
    return read(prefix())


def slots():
    # Enumerate assignments first. All allocation/removal and maintenance
    # callers hold the pool lock. Starts keep the same assignment.
    assigned = {row["service_name"]: row for row in registry.rows()}
    states = inventory()
    for name in sorted(set(states) | {n for n in assigned if owns(n)}):
        row = assigned.get(name)
        state = states.get(name, "MISSING")
        yield dict(service_name=name, state=state,
                   strategy_id=row["strategy_id"] if row else None,
                   available=row is None and state == "STOPPED")


def select(action, count):
    current = list(slots())
    if action == "repair":
        return [s["service_name"] for s in current if s["state"] in ("STOPPED", "MISSING")]
    if type(count) is not int or not 1 <= count <= 9999:
        raise ValueError("Count must be between 1 and 9999")
    if action == "provision":
        used = {s["service_name"] for s in current}
        stem = prefix()
        names = [stem + f"{i:04d}" for i in range(1, 10000)]
        selected = [n for n in names if n not in used][:count]
    elif action == "deprovision":
        selected = [s["service_name"] for s in reversed(current) if s["available"]][:count]
    else:
        raise ValueError("Unknown service operation")
    if len(selected) != count:
        raise ValueError("Insufficient free slots for requested operation")
    return selected
