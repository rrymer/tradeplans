"""Shared CLI and MCP lifecycle. Only the native worker executes a strategy."""
from dataclasses import asdict, dataclass, field
from functools import wraps
from hashlib import sha256
from pathlib import Path
import re
import sqlite3
import subprocess
import time

from tradeplans.execution.live import _load
from tradeplans.locks import file_lock, lock_path
from tradeplans.store import database, instances, journal_reader
from . import native, pool, registry
from contextlib import nullcontext

ACTIVE = {"STARTING", "BOOTING", "READY", "RUNNING", "STOPPING"}
TIMEOUT = 45


@dataclass
class Result:
    code: str
    message: str = ""
    records: list[dict] = field(default_factory=list)
    environment: str = field(default_factory=lambda: str(database.default_db_path()))


def _boundary(fn):
    @wraps(fn)
    def checked(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (FileExistsError, sqlite3.IntegrityError):
            return Result("ALREADY_EXISTS", "Strategy ID or file already exists")
        except PermissionError:
            return Result("PERMISSION_DENIED", "Check service and file permissions")
        except (TimeoutError, subprocess.TimeoutExpired):
            return Result("TIMEOUT", "Inspect status before retrying")
        except (ValueError, FileNotFoundError) as exc:
            return Result("INVALID_DEFINITION", str(exc))
        except database.DatabaseError as exc:
            return Result("INVALID_STATE", str(exc))
        except Exception as exc:
            return Result("INTERNAL_ERROR", type(exc).__name__)
    return checked


def _lock(key):
    db = database.default_db_path()
    return file_lock(lock_path(db.parent / ".locks", "service", f"{db}:{key}"), timeout=5)


def _result(row, code="OK", message=""):
    if not row:
        return Result("NOT_FOUND", "Exact ID required")
    return Result(code, message, [row])


def _refresh(row):
    if row and row["state"] in ACTIVE:
        if row["pid"] and not native.verified(row):
            return dict(row, state="INTERRUPTED")
        if not row["pid"] and not native.pid(row["service_name"]):
            return dict(row, state="INTERRUPTED")
    return row


@_boundary
def install_strategy(*, strategy_yaml=None, file_path=None):
    if (file_path is None) == (strategy_yaml is None):
        raise ValueError("Specify one YAML source")
    if file_path is not None:
        path = Path(file_path).expanduser().resolve()
        if path.suffix.lower() not in (".yaml", ".yml"):
            raise ValueError("Expected a YAML file")
        source = path.read_bytes()
    else:
        source = strategy_yaml.encode()
    key = _load(source).id
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", key):
        raise ValueError("Use a portable strategy ID")
    if file_path is None:
        path = database.default_db_path().parent / "strategies" / (key + ".yaml")
        if path.parent.is_symlink() or re.fullmatch(r"(?i)CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", key.split(".")[0]):
            raise ValueError("Invalid strategy destination")
    with _lock(key), pool.lock() if pool.enabled() else nullcontext():
        existing = registry.current(key)
        if existing:
            return _result(existing, "ALREADY_EXISTS")
        pooled = pool.enabled()
        if pooled:
            name = next((s["service_name"] for s in pool.slots() if s["available"]), None)
            if name is None:
                return Result("NO_AVAILABLE_SERVICES", "No stopped, unassigned slot in this environment")
        else:
            name = native.service_name(key)
        digest = sha256(source).hexdigest()
        created = False
        try:
            if file_path is None:
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                # Retry only an identical failed installation. Never replace
                # a retained definition or follow an existing symlink.
                retry = (pooled and path.exists() and not path.is_symlink()
                         and registry.rows("strategy_id=? AND file_path=? AND definition_hash=? "
                                           "AND state='INSTALL_FAILED'", (key, str(path), digest))
                         and path.read_bytes() == source)
                if not retry:
                    with path.open("xb") as stream:
                        created = True
                        stream.write(source)
            if pooled:
                # Invalidate pending cutovers under the same pool lock before assigning.
                from tradeplans.strategy_release import configured_pointer
                pointer = configured_pointer()
                if pointer is not None:
                    (pointer.parent / "deployment.guard").unlink(missing_ok=True)
            registry.register(key, path, digest, name, installed=pooled)
        except Exception:
            if created:
                path.unlink(missing_ok=True)
            raise
        if pooled:
            return _result(registry.current(key))
        row = registry.current(key)
        try:
            native.install(name)
        except Exception:
            registry.transition(row, "INSTALL_FAILED", current=0)
            raise
        registry.transition(row, "INSTALLED")
        return _result(registry.current(key))


def _blocked(row, blockers):
    return _result(dict(row, blocking_instance_ids=blockers), "INVALID_STATE",
                   "Outstanding ownership or unresolved order. Inspect the blocking instances.")


def _launch(key, submit, resume=None):
    if submit is not True:
        return Result("INVALID_STATE", "Live execution requires explicit submit=True")
    with _lock(key), pool.lock() if pool.enabled() else nullcontext():
        row = registry.current(key)
        if not row:
            return _result(None)
        if pool.enabled():
            name = row["service_name"]
            states = pool.inventory()
            if not pool.owns(name) or name not in states:
                return _result(row, "INVALID_STATE", "Missing or legacy service; inspect services status")
            if states[name] != "STOPPED":
                return _result(row, "ALREADY_RUNNING")
        if native.pid(row["service_name"]):
            return _result(row, "ALREADY_RUNNING")
        if row["state"] in ACTIVE:
            registry.transition(row, "INTERRUPTED")
            row = registry.current(key)
        if row["state"] in {"INSTALLING", "REMOVING"}:
            return _result(row, "INVALID_STATE")
        if resume is not None:
            prior = registry.instance(resume)
            if not prior or not prior["journal_present"]:
                return _missing_journal(resume)
            if (prior["submit"] != 1 or prior["installed_at"] != row["installed_at"]
                    or prior["definition_hash"] != row["definition_hash"]):
                return _result(prior, "INVALID_STATE", "Resume requires the original installation and explicit submit")
            if blockers := registry.exposure_ids(key, excluding=resume):
                return _blocked(prior, blockers)
            row = prior
            journal = next((i for i in instances.list_instances() if i.instance_id == resume), None)
            if not journal or journal.status != "Unfinished" or journal.definition_hash != row["definition_hash"]:
                return _result(row, "INVALID_STATE", "Check journal and reconcile before resuming")
        elif blockers := registry.exposure_ids(key):
            return _blocked(row, blockers)
        if sha256(Path(row["file_path"]).read_bytes()).hexdigest() != row["definition_hash"]:
            return _result(row, "INVALID_DEFINITION", "Installed YAML changed")
        row = registry.prepare(row, submit, resume is not None)
        failure = "START_FAILED"
        detail = "Service start interrupted"
        stage = "Service start"
        try:
            native.start(row["service_name"])
            deadline = time.monotonic() + TIMEOUT
            while time.monotonic() < deadline:
                row = registry.current(key)
                stage = f"Waiting for worker in {row['state']}"
                if row["state"] == "READY":
                    reason = native.verification_error(row)
                    if reason:
                        detail = reason
                        break
                    if registry.transition(row, "RUNNING"):
                        return _result(registry.current(key))
                if row["state"] not in ACTIVE:
                    return _result(row, failure, row["exit_detail"] or f"Worker entered {row['state']}")
                # A demand-start service may not have a PID yet. Only READY
                # permits execution, and the startup deadline still applies.
                time.sleep(.1)
            else:
                raise TimeoutError
        except (TimeoutError, subprocess.TimeoutExpired):
            failure = "TIMEOUT"
            detail = f"Startup timed out in {row['state']}"
        except PermissionError as exc:
            failure = "PERMISSION_DENIED"
            detail = f"{stage} denied: {native.error_label(exc)}"
        except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
            detail = f"{stage} failed: {native.error_label(exc)}"
        finally:
            # Preserve a more specific failure already recorded by the worker.
            last = registry.current(key)
            if last["state"] in {"STARTING", "BOOTING", "READY"}:
                registry.transition(last, "FAILED", exit_detail=detail)
        last = registry.current(key)
        return _result(last, failure, last["exit_detail"] or detail)


@_boundary
def start_strategy(strategy_id, submit=False):
    return _launch(strategy_id, submit)


@_boundary
def resume_strategy(instance_id, submit=False):
    row = registry.instance(instance_id)
    if not row:
        return _result(None)
    return _launch(row["strategy_id"], submit, instance_id)


@_boundary
def stop_strategy(instance_id):
    row = registry.instance(instance_id)
    if not row:
        return _result(None)
    with _lock(row["strategy_id"]):
        row = registry.instance(instance_id)
        if (not row["current"] or row["state"] != "RUNNING"
                or (pool.enabled() and not pool.owns(row["service_name"])) or not native.verified(row)):
            return _result(row, "INVALID_STATE")
        if not registry.transition(row, "STOPPING"):
            return _result(row, "STOP_FAILED")
        deadline = time.monotonic() + TIMEOUT
        while time.monotonic() < deadline:
            if not native.pid(row["service_name"]):
                latest = registry.instance(instance_id)
                return _result(latest, "OK" if latest["state"] == "STOPPED" else "STOP_FAILED")
            time.sleep(.2)
        return _result(registry.instance(instance_id), "TIMEOUT")


@_boundary
def remove_strategy(strategy_id):
    with _lock(strategy_id), pool.lock() if pool.enabled() else nullcontext():
        row = registry.current(strategy_id)
        if not row:
            return _result(None)
        if pool.enabled():
            name = row["service_name"]
            if not pool.owns(name) and (name != native.service_name(strategy_id) or not native.absent(name)):
                return _result(row, "INVALID_STATE", "Retire the legacy OS service administratively first")
            if pool.owns(name) and pool.inventory().get(name) != "STOPPED":
                return _result(row, "INVALID_STATE", "Service missing or not stopped")
            if blockers := registry.exposure_ids(strategy_id):
                return _blocked(row, blockers)
            if not registry.transition(row, "REMOVED", current=0):
                return _result(row, "INVALID_STATE", "Concurrent change during removal")
            return _result(registry.rows("service_id=?", (row["service_id"],))[0])
        if blockers := registry.exposure_ids(strategy_id):
            return _blocked(row, blockers)
        # An interrupted removal can be retried after the manager has already
        # unregistered the service. Never use a stale PID to terminate anything.
        if row["state"] in {"INSTALLING", "REMOVING"} and native.absent(row["service_name"]):
            registry.transition(row, "REMOVED", current=0)
            return _result(registry.rows("service_id=?", (row["service_id"],))[0])
        if native.pid(row["service_name"]):
            return _result(row, "INVALID_STATE", "Service is running")
        if not registry.transition(row, "REMOVING"):
            return _result(row, "INVALID_STATE")
        native.remove(row["service_name"])
        registry.transition(registry.current(strategy_id), "REMOVED", current=0)
        return _result(registry.rows("service_id=?", (row["service_id"],))[0])


@_boundary
def get_strategy(strategy_id):
    row = _refresh(registry.current(strategy_id))
    if row:
        row["blocking_instance_ids"] = registry.exposure_ids(strategy_id)
    return _result(row)


@_boundary
def list_strategies():
    return Result("OK", records=[_refresh(r) for r in registry.rows()])


def _history(strategy_id=None, instance_id=None):
    journal = {r.instance_id: asdict(r) for r in instances.list_instances()}
    result = []
    for row in registry.rows("instance_id IS NOT NULL"):
        info = journal.pop(row["instance_id"], None)
        if strategy_id is not None and row["strategy_id"] != strategy_id:
            continue
        if instance_id is not None and row["instance_id"] != instance_id:
            continue
        result.append(dict(_refresh(row) if row["current"] else row, journal=info))
    for info in journal.values():
        if strategy_id is not None and info["plan_id"] != strategy_id:
            continue
        if instance_id is None or info["instance_id"] == instance_id:
            result.append(dict(instance_id=info["instance_id"], strategy_id=info["plan_id"],
                               state="UNMANAGED", journal=info))
    return result


@_boundary
def list_instances(strategy_id=None):
    return Result("OK", records=_history(strategy_id))


@_boundary
def get_instance(instance_id):
    return _result(next(iter(_history(instance_id=instance_id)), None))


@_boundary
def service_status():
    if not pool.enabled():
        return Result("UNSUPPORTED", "Service pools require Windows")
    with pool.lock():
        records = list(pool.slots())
    free = sum(slot["available"] for slot in records)
    total = sum(slot["state"] != "MISSING" for slot in records)
    return Result("OK", f"{free} available of {total} provisioned", records)


@_boundary
def strategy_version():
    """Inspect selected worker distribution and observed per-service process version."""
    from importlib.metadata import version
    from tradeplans.strategy_release import (configured_pointer, current_packages, package_version,
                                             matches_image, reported_version)
    pointer = configured_pointer()
    if pointer is None:
        return Result("INVALID_STATE", "Strategy release selector not configured")
    if not pool.enabled():
        return Result("UNSUPPORTED", "Service pools require Windows")
    from tradeplans.windows_service import query_definition
    db = database.default_db_path()
    with pool.lock():
        selected = package_version(current_packages(pointer))
        records = []
        for name, state in sorted(pool.inventory().items()):
            try:
                configured = matches_image(query_definition(name)[3], pointer, name)
            except Exception:
                configured = False
            observed = None
            if state == "RUNNING" and configured:
                try:
                    pid = native.pid(name)
                    observed = reported_version(db, name, pid, native.process_start(pid))
                except Exception:
                    pass
            records.append(dict(service_name=name, state=state,
                                configured_version=selected if configured else None,
                                running_version=observed,
                                version_status=("UNVERIFIED" if not configured else
                                    "SELECTED" if state == "STOPPED" else
                                    "MATCH" if observed == selected else
                                    "MISMATCH" if observed is not None else "UNVERIFIED")))
    return Result("OK", f"Selected strategy version {selected}; controller version {version('tradeplans')}", records)


def _missing_journal(instance_id):
    strategy_id = instances.unjournaled_strategy(instance_id)
    if strategy_id is None:
        return _result(None)
    return Result("INVALID_STATE", instances.missing_journal_message(instance_id, strategy_id))


@_boundary
def journal_status(instance_id: str) -> Result:
    summary = journal_reader.journal_status(instance_id)
    return _result(summary) if summary else _missing_journal(instance_id)


@_boundary
def tail_journal(instance_id=None, *, lines=20, after=None) -> Result:
    if type(lines) is not int or not 1 <= lines <= 100:
        return Result("INVALID_ARGUMENT", "Specify 1 to 100 events")
    if after is not None and (type(after) is not int or not 0 <= after < 2**63):
        return Result("INVALID_ARGUMENT", "Invalid journal cursor")
    if instance_id is not None and journal_reader.journal_status(instance_id) is None:
        return _missing_journal(instance_id)
    if not database.default_db_path().exists():
        return Result("OK")
    events = journal_reader.read_events(instance_id, lines=lines, after=after, batch_size=lines)
    # Raw broker responses and request bodies stay in the local journal.
    for event in events:
        for key in ("snapshot", "payload"):
            event["data"].pop(key, None)
    return Result("OK", records=events)


def _journal_action(instance_id, *, reason=None):
    from tradeplans.brokers.schwab import api, auth
    from tradeplans.brokers.schwab.transport import SchwabHTTPTransport
    from tradeplans.store.journal import JournalError, SQLiteJournal

    summary = journal_reader.journal_status(instance_id)
    if summary is None:
        return _missing_journal(instance_id)
    assignment = registry.instance(instance_id)
    guard = _lock(assignment["strategy_id"]) if assignment else nullcontext()
    with guard:
        if assignment:
            row = registry.instance(instance_id)
            if row["current"] and row["state"] in ACTIVE and native.pid(row["service_name"]):
                return _result(row, "INVALID_STATE", "Stop the running instance first")
        try:
            account = api.account_numbers()
            with SQLiteJournal(instance_id, summary["definition_hash"], account) as journal:
                if reason is not None:
                    event = journal.abandon(reason=reason)
                    return _result(dict(instance_id=instance_id, status="Abandoned",
                                        released_legs=event.data["released_legs"], sequence=event.sequence),
                                   message="Local ownership released. No orders canceled or positions liquidated.")
                event = journal.reconcile_order(SchwabHTTPTransport(account))
                return _result(dict(instance_id=instance_id, status="Suspended", sequence=event.sequence,
                                    order_id=event.data["order_id"], order_status=event.data["status"]),
                               message="Order reconciled. Execution remains suspended.")
        except JournalError as exc:
            return Result("INVALID_STATE", str(exc))
        except (api.SchwabAPIError, auth.AuthError) as exc:
            return Result("BROKER_ERROR", type(exc).__name__)


@_boundary
def abandon_strategy(instance_id, reason="Operator requested abandonment") -> Result:
    if not isinstance(reason, str) or not reason.strip():
        return Result("INVALID_ARGUMENT", "Abandonment reason required")
    return _journal_action(instance_id, reason=reason)


@_boundary
def reconcile_strategy(instance_id) -> Result:
    return _journal_action(instance_id)


def _account_snapshot(fetch, **kwargs):
    from tradeplans.brokers.schwab.api import SchwabAPIError
    from tradeplans.brokers.schwab.auth import AuthError
    from tradeplans.credentials import CredentialError

    try:
        return _result(fetch(**kwargs))
    except (AuthError, CredentialError):
        return Result("AUTH_ERROR", "Check Schwab authentication in the server environment")
    except (SchwabAPIError, TimeoutError, OSError):
        return Result("BROKER_ERROR", "Could not retrieve Schwab account or market data")
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return Result("INVALID_STATE", "Expected a valid snapshot from exactly one Schwab account")


@_boundary
def position_dashboard(symbol=None, *, technicals=False) -> Result:
    from tradeplans.monitoring.positions import dashboard_snapshot

    if symbol is not None and (not isinstance(symbol, str) or not symbol.strip()):
        return Result("INVALID_ARGUMENT", "Provide a nonempty instrument symbol")
    if type(technicals) is not bool:
        return Result("INVALID_ARGUMENT", "technicals must be a boolean")
    return _account_snapshot(dashboard_snapshot, symbol=symbol, technicals=technicals)


@_boundary
def account_funds() -> Result:
    from tradeplans.monitoring.positions import funds_snapshot

    return _account_snapshot(funds_snapshot)
