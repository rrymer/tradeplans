"""Read committed journal events without an execution session or writer lock."""
from contextlib import closing
import json
from pathlib import Path

from tradeplans.cli.tasks import Task
from tradeplans.store import database


def read_events(instance_id: str | None = None, *, path=None, after: int | None = None,
                lines: int = 20) -> list[dict]:
    """Read one instance by sequence, or all instances by SQLite insertion rowid.

    The global cursor is local to the current append-only database, not a
    durable event identifier. Do not replace or VACUUM the database while following.
    """
    if instance_id is not None and (not isinstance(instance_id, str) or not instance_id.strip()):
        raise ValueError("Instance ID must be nonempty when supplied")
    if type(lines) is not int or lines < 0:
        raise ValueError("Line count must be nonnegative")
    if after is not None and (type(after) is not int or after < 0):
        raise ValueError("Event cursor must be nonnegative")
    source = database.default_db_path() if path is None else Path(path).expanduser().resolve()
    with closing(database._open(source, "ro")) as db:
        if database._version(db) != database.SCHEMA_VERSION:
            raise database.DatabaseError("Unsupported journal schema")
        if instance_id is None:
            # strategy_event is a rowid table with a composite primary key.
            # SQLite serializes writers, so insertion order spans instances.
            if after is None:
                rows = db.execute("""SELECT e.rowid AS journal_cursor, e.*, i.definition_hash
                    FROM strategy_event e JOIN strategy_instance i USING(instance_id)
                    ORDER BY e.rowid DESC LIMIT ?""", (lines,)).fetchall()[::-1]
            else:
                rows = db.execute("""SELECT e.rowid AS journal_cursor, e.*, i.definition_hash
                    FROM strategy_event e JOIN strategy_instance i USING(instance_id)
                    WHERE e.rowid > ? ORDER BY e.rowid LIMIT 1000""", (after,)).fetchall()
        elif after is None:
            rows = db.execute("""SELECT e.*, i.definition_hash FROM strategy_event e
                JOIN strategy_instance i USING(instance_id)
                WHERE e.instance_id=? ORDER BY e.sequence DESC LIMIT ?""",
                (instance_id, lines)).fetchall()[::-1]
        else:
            rows = db.execute("""SELECT e.*, i.definition_hash FROM strategy_event e
                JOIN strategy_instance i USING(instance_id)
                WHERE e.instance_id=? AND e.sequence>? ORDER BY e.sequence LIMIT 1000""",
                (instance_id, after)).fetchall()
        return [{**{k: row[k] for k in row.keys() if k != "data_json"},
                 "data": json.loads(row["data_json"])} for row in rows]


def tail_task(instance_id: str | None = None, *, path=None, lines=20, follow=False, interval=1.0):
    if type(lines) is not int or lines < 0:
        raise ValueError("Line count must be nonnegative")
    cursor = None
    cursor_key = "journal_cursor" if instance_id is None else "sequence"

    def update():
        nonlocal cursor
        # For -n 0 -f, establish a high-water mark without printing history.
        if cursor is None and lines == 0:
            latest = read_events(instance_id, path=path, lines=1)
            cursor = latest[-1][cursor_key] if latest else 0
            return not follow
        events = read_events(instance_id, path=path, after=cursor, lines=lines)
        for event in events:
            print(json.dumps(event, separators=(",", ":")), flush=True)
            cursor = event[cursor_key]
        if cursor is None:
            cursor = 0
        return not follow

    return Task(update, interval)
