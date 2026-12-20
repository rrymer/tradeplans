"""Read-only discovery of durable strategy instances."""
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path

from tradeplans.store import database
from tradeplans.strategy.loader import YamlDocumentLoader, DocumentLoadError


@dataclass(frozen=True)
class InstanceSummary:
    instance_id: str
    short_id: str
    plan_id: str | None
    definition_hash: str
    step: str
    status: str
    last_activity: str | None


def _prefix(value, ids):
    for length in range(min(8, len(value)), len(value) + 1):
        prefix = value[:length]
        if sum(item.startswith(prefix) for item in ids) == 1:
            return prefix
    return value


def _read(path):
    source = database.default_db_path() if path is None else Path(path).expanduser().resolve()
    if not source.exists():
        return []
    with closing(database._open(source, "ro")) as db:
        if database._version(db) != database.SCHEMA_VERSION:
            raise database.DatabaseError("Unsupported journal schema; run db migrate explicitly")
        return [dict(row) for row in db.execute("""
            SELECT i.*,
                (SELECT data_json FROM strategy_event e
                 WHERE e.instance_id=i.instance_id AND e.kind='PLAN_VERSION_ACTIVATED'
                 ORDER BY sequence LIMIT 1) AS activation,
                (SELECT occurred_at FROM strategy_event e WHERE e.instance_id=i.instance_id
                 ORDER BY sequence DESC LIMIT 1) AS last_activity,
                (SELECT kind FROM strategy_event e WHERE e.instance_id=i.instance_id
                 AND e.kind IN ('RULE_INVOKED','RULE_COMPLETED')
                 ORDER BY sequence DESC LIMIT 1) AS last_rule,
                EXISTS(SELECT 1 FROM strategy_event e WHERE e.instance_id=i.instance_id
                       AND e.kind='RUN_ABANDONED') AS abandoned,
                EXISTS(SELECT 1 FROM action_invocation a WHERE a.instance_id=i.instance_id
                       AND a.resolved=0) AS pending,
                EXISTS(SELECT 1 FROM strategy_owned_leg l WHERE l.instance_id=i.instance_id
                       AND l.quantity != 0) AS exposed
            FROM strategy_instance i
        """)]


def _identities(path=None):
    """Include reserved worker IDs so a prefix cannot target a different journal."""
    source = database.default_db_path() if path is None else Path(path).expanduser().resolve()
    if not source.exists():
        return {}
    with closing(database._open(source, "ro")) as db:
        if database._version(db) != database.SCHEMA_VERSION:
            raise database.DatabaseError("Unsupported journal schema; run db migrate explicitly")
        return dict(db.execute("""
            SELECT instance_id, NULL FROM strategy_instance
            UNION ALL
            SELECT s.instance_id, s.strategy_id FROM strategy_service s
            WHERE s.instance_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM strategy_instance i WHERE i.instance_id=s.instance_id)
        """))


def unjournaled_strategy(instance_id):
    return _identities().get(instance_id)


def missing_journal_message(instance_id, strategy_id):
    return (f"Service instance {instance_id} has no execution journal in this database. "
            f"Inspect history with tradeplans strategy instances {strategy_id}. "
            "Only journaled executions can be abandoned, reconciled or resumed.")


def resolve_instance_id(prefix, *, path=None):
    if not isinstance(prefix, str) or not prefix.strip():
        raise ValueError("Instance ID required")
    ids = _identities(path)
    if prefix not in ids:
        matches = [value for value in ids if value.startswith(prefix)]
        if len(matches) != 1:
            raise ValueError("Ambiguous instance ID" if matches else "Unknown instance ID")
        prefix = matches[0]
    if ids[prefix] is not None:
        raise ValueError(missing_journal_message(prefix, ids[prefix]))
    return prefix


def list_instances(*, plan_path=None, path=None):
    plan = None
    plan_id_filter = None
    definition_hash = None
    if plan_path is not None:
        source = Path(plan_path).expanduser().read_bytes()
        definition_hash = sha256(source).hexdigest()
        loader = YamlDocumentLoader()
        document = loader._parse_mapping(source.decode("utf-8-sig"))
        definition = document.get("strategy")
        if not isinstance(definition, dict) or not isinstance(definition.get("id"), str):
            raise DocumentLoadError("Plan filter requires strategy.id")
        plan_id_filter = definition["id"]
        # Listing must not resolve option metadata or call a broker.
        if all(isinstance(p, dict) and str(p.get("type")).upper() == "EQUITY"
               for p in definition.get("positions", {}).values()):
            plan = loader.load(source.decode("utf-8-sig"))
    rows = _read(path)
    ids = _identities(path) if rows else {}
    summaries = []
    for row in rows:
        metadata = json.loads(row["activation"] or "{}")
        plan_id = metadata.get("plan")
        same_definition = definition_hash is not None and row["definition_hash"] == definition_hash
        if plan_id_filter is not None and not same_definition and plan_id != plan_id_filter:
            continue
        if same_definition and plan_id is None:
            plan_id = plan_id_filter
        if row["abandoned"]:
            status = "Abandoned"
        elif row["suspended"]:
            status = "Suspended"
        elif row["pending"] or row["last_rule"] == "RULE_INVOKED":
            status = "Interrupted"
        elif (not row["exposed"] and (
                row["active_step_key"] in metadata.get("terminal_steps", [])
                or (same_definition and plan is not None and row["active_step_key"] in plan.steps
                    and plan.steps[row["active_step_key"]].is_terminal))):
            status = "Completed"
        else:
            status = "Unfinished"
        activity = row["last_activity"]
        if activity is not None:
            activity = datetime.fromisoformat(activity).astimezone(timezone.utc).isoformat()
        summaries.append(InstanceSummary(
            row["instance_id"], _prefix(row["instance_id"], ids), plan_id,
            row["definition_hash"], row["active_step_key"], status, activity))
    summaries.sort(key=lambda row: (row.last_activity or "", row.instance_id), reverse=True)
    summaries.sort(key=lambda row: row.status in ("Completed", "Abandoned"))
    return summaries
