"""Durable, single-host execution journal and conservative ownership projection.

One process owns each active instance. Independent instances share the journal.
No automatic recovery of uncertain submissions; explicit adoption only.
"""
from __future__ import annotations

import hashlib
import json
import os
from contextlib import ExitStack, closing, contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

from tradeplans import conf
from tradeplans.brokers.schwab.instruments import instrument_key
from tradeplans.execution.broker import ExecutionContext, ReservationJournal
from tradeplans.execution.order import OrderInstruction
from tradeplans.execution.rule_state import RULE_EVENTS, RuleState
from tradeplans.execution.startup import RecoveredInstance, ReservedOrder
from tradeplans.execution.state import EventKind, StrategyEvent
from tradeplans.locks import LockBusy, file_lock, lock_path
from tradeplans.strategy.core import EquityPosition, LegSide, OptionsPosition

from . import database


class JournalError(RuntimeError):
    """Journal evidence is missing, conflicting, or unsafe."""


_TERMINAL = {"FILLED", "CANCELED", "EXPIRED", "REJECTED"}
_ORDER_EVENTS = {EventKind.ACTION_RESERVED, EventKind.ORDER_LINKED,
                 EventKind.ORDER_OBSERVED, EventKind.ACTION_RESOLVED}
_SIGNS = {"BUY": 1, "BUY_TO_COVER": 1, "SELL": -1, "SELL_SHORT": -1,
          "BUY_TO_OPEN": 1, "BUY_TO_CLOSE": 1, "SELL_TO_OPEN": -1, "SELL_TO_CLOSE": -1}


def _json(value: Any) -> str:
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _integer(value: Any, *, minimum: int = 0) -> int:
    if type(value) not in (int, float) or not minimum <= value < 2**63 or int(value) != value:
        raise JournalError("Expected an exact nonnegative integral quantity or ID")
    return int(value)


def _order_id(value: Any) -> int:
    if type(value) is not int:
        raise JournalError("Expected an integer broker order ID")
    return _integer(value, minimum=1)


def _legs(payload: dict) -> list[tuple[str, str, str, int]]:
    result = []
    if not isinstance(payload, dict) or not isinstance(payload.get("orderLegCollection"), list):
        raise JournalError("Missing order legs")
    for leg in payload["orderLegCollection"]:
        if not isinstance(leg, dict) or not isinstance(leg.get("instrument"), dict):
            raise JournalError("Invalid order leg")
        instrument = leg["instrument"]
        asset, symbol = instrument_key(instrument)
        side = leg.get("instruction")
        if asset not in ("EQUITY", "OPTION") or not isinstance(symbol, str) or not symbol.strip() or side not in _SIGNS:
            raise JournalError("Unsupported order leg")
        result.append((asset, symbol, side, _integer(leg.get("quantity"), minimum=1)))
    if not result or len({(a, s) for a, s, _, _ in result}) != len(result):
        raise JournalError("Empty or duplicate order legs")
    return result


class SQLiteJournal(ReservationJournal):
    """Explicitly acquired local instance session; FULL synchronous commits.

    The account key is a SHA-256 digest of the encrypted account identifier.
    A session is intentionally not transferable or renewable. A crashed process
    releases the OS lock, but its unresolved reservations remain in SQLite.
    """
    durable = True

    def __init__(self, instance_id: str, definition_hash: str, account_hash: str,
                 *, path: str | Path | None = None):
        for value in (instance_id, definition_hash, account_hash):
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Instance, definition and account identifiers required")
        self.instance_id = instance_id
        self.definition_hash = definition_hash
        self.account_key = hashlib.sha256(account_hash.encode()).hexdigest()
        self.path = database.default_db_path() if path is None else Path(path).expanduser().resolve()
        self._locks: ExitStack | None = None
        self._owner_pid: int | None = None
        self._lock_dir = self.path.with_name(self.path.name + ".locks")

    def _require_session(self):
        if self._locks is None or self._owner_pid != os.getpid():
            raise JournalError("Acquire the execution session in this process first")

    def __enter__(self):
        if self._locks is not None:
            raise JournalError("Session already acquired")
        with ExitStack() as locks:
            try:
                # Older POSIX clients take this same lock exclusively. Keep them
                # out while allowing all new independent instances to coexist.
                if os.name != "nt":
                    legacy = Path(str(self.path) + ".execution.lock")
                    locks.enter_context(file_lock(legacy, shared=True))
                instance = lock_path(self._lock_dir, "instance", self.instance_id)
                locks.enter_context(file_lock(instance))
            except LockBusy as exc:
                raise JournalError("Another execution session owns this instance or database") from exc
            # Serialize initial schema creation only, never the whole run.
            with file_lock(self._lock_dir / "initialize.lock", timeout=conf.DB_TIMEOUT_SECONDS):
                database.initialize(self.path)
            self._owner_pid = os.getpid()
            self._locks = locks.pop_all()
        return self

    def __exit__(self, *_):
        if self._locks is not None:
            locks, self._locks = self._locks, None
            self._owner_pid = None
            locks.close()

    @contextmanager
    def active_instruments(self, instruments):
        """Retain the disjoint-instrument rule even across fresh instance IDs."""
        self._require_session()
        with ExitStack() as locks:
            for key in sorted(instruments):
                identity = json.dumps([self.account_key, *key])
                path = lock_path(self._lock_dir, "instrument", identity)
                try:
                    locks.enter_context(file_lock(path))
                except LockBusy as exc:
                    raise JournalError("Another live strategy uses this instrument") from exc
            yield

    @contextmanager
    def account_guard(self, instruments):
        """Coordinate the final broker read and decision, outside SQLite transactions."""
        self._require_session()
        path = lock_path(self._lock_dir, "account", self.account_key)
        with file_lock(path, timeout=conf.HTTP_TIMEOUT_SECONDS * 4):
            with self._transaction() as db:
                self._check_pending_legs(db, instruments)
            yield

    def _check_pending_legs(self, db, instruments):
        # Reservations survive crashes, including the ambiguous pre-link window.
        # Unknown or malformed evidence must never be treated as an empty order.
        rows = db.execute("""SELECT a.payload_json FROM action_invocation a
            JOIN strategy_instance i USING(instance_id)
            WHERE i.account_key=? AND a.resolved=0""", (self.account_key,))
        for row in rows:
            try:
                legs = _legs(json.loads(row["payload_json"]))
            except (TypeError, ValueError, KeyError) as exc:
                raise JournalError("Cannot verify unresolved strategy order legs") from exc
            if any((asset, symbol) in instruments for asset, symbol, _, _ in legs):
                raise JournalError("Account has unresolved strategy orders for this instrument")

    @contextmanager
    def _transaction(self):
        self._require_session()
        with closing(database.connect(self.path)) as db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def _instance(self, db):
        row = db.execute("SELECT * FROM strategy_instance WHERE instance_id=?",
                         (self.instance_id,)).fetchone()
        if row is None or row["definition_hash"] != self.definition_hash or row["account_key"] != self.account_key:
            raise JournalError("Instance missing or pinned identity differs")
        return row

    def _check_event(self, event):
        if not isinstance(event, StrategyEvent) or event.sequence is not None:
            raise JournalError("Expected an unsequenced strategy event")
        if event.instance_id != self.instance_id or event.definition_hash != self.definition_hash:
            raise JournalError("Event identity differs from session")
        _json(dict(event.data))

    def _append(self, db, event):
        sequence = db.execute(
            "SELECT COALESCE(MAX(sequence),0)+1 FROM strategy_event WHERE instance_id=?",
            (self.instance_id,)).fetchone()[0]
        db.execute("INSERT INTO strategy_event VALUES (?,?,?,?,?,?,?,?)",
                   (self.instance_id, sequence, event.kind.value, event.step_key,
                    event.action_path, event.invocation_id, event.occurred_at.isoformat(),
                    _json(dict(event.data))))
        return replace(event, sequence=sequence)

    def activate(self, entry_step: str, *, plan_id: str | None = None,
                 terminal_steps: tuple[str, ...] = ()) -> StrategyEvent:
        """Explicit creation only; existing identities cannot be reactivated."""
        if not isinstance(entry_step, str) or not entry_step.strip():
            raise ValueError("Entry step required")
        if any(not isinstance(step, str) or not step for step in terminal_steps):
            raise ValueError("Terminal step keys must be nonempty strings")
        metadata = {"plan": plan_id} if plan_id is not None else {}
        if terminal_steps:
            metadata["terminal_steps"] = list(terminal_steps)
        event = StrategyEvent(kind=EventKind.PLAN_VERSION_ACTIVATED,
                              instance_id=self.instance_id, definition_hash=self.definition_hash,
                              step_key=entry_step,
                              data=metadata)
        with self._transaction() as db:
            if db.execute("SELECT 1 FROM strategy_instance WHERE instance_id=?",
                          (self.instance_id,)).fetchone():
                raise JournalError("Instance already exists")
            db.execute("INSERT INTO strategy_instance(instance_id,definition_hash,account_key,active_step_key) VALUES (?,?,?,?)",
                       (self.instance_id, self.definition_hash, self.account_key, entry_step))
            return self._append(db, event)

    def _abandoned(self, db):
        return db.execute("SELECT 1 FROM strategy_event WHERE instance_id=? AND kind=?",
                          (self.instance_id, EventKind.RUN_ABANDONED.value)).fetchone() is not None

    def abandon(self, *, reason: str = "Operator requested abandonment") -> StrategyEvent:
        """Permanently retire an instance and release only its local ownership.

        Requires the acquired execution lock and no unresolved broker invocation.
        Preserve the historical rule/order/fill evidence, including incomplete
        rules; never cancel orders or liquidate holdings. Release and event commit
        in one transaction. Repeated abandonment is rejected.
        """
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("Abandonment reason required")
        with self._transaction() as db:
            instance = self._instance(db)
            if self._abandoned(db):
                raise JournalError("Instance is already abandoned")
            if self._pending(db):
                raise JournalError("Cannot abandon an instance with an unresolved broker order or reservation")
            released = [dict(row) for row in db.execute(
                """SELECT target,asset_type,symbol,quantity FROM strategy_owned_leg
                   WHERE instance_id=? AND quantity<>0 ORDER BY target,asset_type,symbol""",
                (self.instance_id,))]
            event = StrategyEvent(kind=EventKind.RUN_ABANDONED,
                instance_id=self.instance_id, definition_hash=self.definition_hash,
                step_key=instance["active_step_key"],
                data={"reason": reason, "released_legs": released})
            db.execute("DELETE FROM strategy_owned_leg WHERE instance_id=?", (self.instance_id,))
            db.execute("UPDATE strategy_instance SET suspended=1 WHERE instance_id=?", (self.instance_id,))
            return self._append(db, event)

    def _pending(self, db):
        return db.execute("SELECT * FROM action_invocation WHERE instance_id=? AND resolved=0",
                          (self.instance_id,)).fetchone()

    def _owned(self, db, target):
        return {(r["asset_type"], r["symbol"]): r["quantity"] for r in db.execute(
            "SELECT * FROM strategy_owned_leg WHERE instance_id=? AND target=? AND quantity<>0",
            (self.instance_id, target))}

    def account_owned_legs(self):
        """All attributed quantities, including suspended/historical owners."""
        with self._transaction() as db:
            return self._account_owned(db)

    def _account_owned(self, db):
        result = {}
        for row in db.execute("""SELECT l.asset_type,l.symbol,l.quantity
            FROM strategy_owned_leg l JOIN strategy_instance i USING(instance_id)
            WHERE i.account_key=? AND l.quantity<>0""", (self.account_key,)):
            key = (row["asset_type"], row["symbol"])
            # Opposing claims cannot safely be reconciled against net holdings.
            old = result.get(key, 0)
            if old * row["quantity"] < 0:
                raise JournalError("Conflicting ownership signs")
            result[key] = old + row["quantity"]
        return result

    def adopt_position(self, event: StrategyEvent, *, holdings, requested):
        """Atomically claim verified account legs; never create broker orders."""
        self._check_event(event)
        if event.kind is not EventKind.POSITION_ADOPTED or not all(
                (event.step_key, event.action_path, event.invocation_id, requested)):
            raise JournalError("Incomplete adoption identity")
        target = event.data.get("target")
        if not isinstance(target, str) or not target:
            raise JournalError("Invalid adoption target")
        expected = [{"asset_type": a, "symbol": s, "quantity": q}
                    for (a, s), q in sorted(requested.items())]
        if event.data.get("legs") != expected:
            raise JournalError("Adoption evidence differs from requested legs")
        with self._transaction() as db:
            instance = self._instance(db)
            state = self._rule_state(db)
            if (instance["suspended"] or self._pending(db)
                    or instance["active_step_key"] != event.step_key
                    or state.active is None or state.active[0] != event.step_key
                    or not event.action_path.startswith(f"{event.step_key}/rule[{state.active[1]}]/")):
                raise JournalError("Adoption requires a matching active rule")
            if self._owned(db, target) or db.execute(
                "SELECT 1 FROM strategy_event WHERE instance_id=? AND kind=? AND action_path=?",
                (self.instance_id, event.kind.value, event.action_path),
            ).fetchone():
                raise JournalError("Target already adopted")
            self._check_pending_legs(db, requested)
            claims = self._account_owned(db)
            for key, qty in requested.items():
                actual = holdings.get(key, 0)
                claimed = claims.get(key, 0)
                if (type(qty) is not int or qty == 0 or actual * qty <= 0
                        or claimed * qty < 0 or abs(claimed) + abs(qty) > abs(actual)):
                    raise JournalError("Insufficient unallocated account holdings")
            for (asset, symbol), qty in requested.items():
                db.execute("""INSERT INTO strategy_owned_leg VALUES (?,?,?,?,?)
                    ON CONFLICT(instance_id,target,asset_type,symbol)
                    DO UPDATE SET quantity=excluded.quantity""",
                           (self.instance_id, target, asset, symbol, qty))
            return self._append(db, event)

    def reserve_order(self, event: StrategyEvent) -> StrategyEvent:
        self._check_event(event)
        if event.kind is not EventKind.ACTION_RESERVED or not all((event.step_key, event.action_path, event.invocation_id)):
            raise JournalError("Complete reservation identity required")
        data = event.data
        action, target = data.get("action"), data.get("target")
        if action not in ("BUY", "SELL", "OPEN", "CLOSE", "CANCEL") or not isinstance(target, str) or not target:
            raise JournalError("Invalid reserved action")
        with self._transaction() as db:
            instance = self._instance(db)
            if instance["suspended"] or instance["active_step_key"] != event.step_key or self._pending(db):
                raise JournalError("Instance suspended, wrong step, or unresolved invocation")
            if db.execute("SELECT 1 FROM action_invocation WHERE instance_id=? AND invocation_id=?",
                          (self.instance_id, event.invocation_id)).fetchone():
                raise JournalError("Duplicate invocation")
            # This first slice does not restore repeat eligibility. Conservatively
            # prohibit a second reservation for a previously invoked action path.
            if db.execute("SELECT 1 FROM action_invocation WHERE instance_id=? AND step_key=? AND action_path=?",
                          (self.instance_id, event.step_key, event.action_path)).fetchone():
                raise JournalError("Repeat authorization has not been implemented")
            payload, order_id = data.get("payload"), data.get("order_id")
            if action == "CANCEL":
                # The blocking runner cannot safely cancel a working invocation
                # while retaining its unresolved reservation. Do not bypass it.
                raise JournalError("Cancellation continuation is not implemented")
            if order_id is not None:
                raise JournalError("New reservation must not have a broker ID")
            legs = _legs(payload)
            self._check_pending_legs(db, {(asset, symbol) for asset, symbol, _, _ in legs})
            owned = self._owned(db, target)
            if action == "CLOSE":
                for asset, symbol, side, qty in legs:
                    current = owned.get((asset, symbol), 0)
                    if not current or current * _SIGNS[side] >= 0 or qty > abs(current):
                        raise JournalError("Close exceeds or conflicts with owned exposure")
                if set(owned) != {(a, s) for a, s, _, _ in legs}:
                    raise JournalError("Close does not cover the owned leg set")
            elif owned:
                # Only increase a matching option structure; never reverse exposure.
                if (action != "OPEN" or set(owned) != {(a, s) for a, s, _, _ in legs}
                        or any(a != "OPTION" or side not in ("BUY_TO_OPEN", "SELL_TO_OPEN")
                               or owned[(a, s)] * _SIGNS[side] <= 0
                               for a, s, side, _ in legs)):
                    raise JournalError("Entry conflicts with owned exposure")
                # Existing and new quantities must have identical leg proportions.
                a0, s0, _, q0 = legs[0]
                if any(abs(owned[(a, s)]) * q0 != abs(owned[(a0, s0)]) * qty
                       for a, s, _, qty in legs):
                    raise JournalError("Entry changes owned leg proportions")
            db.execute("INSERT INTO action_invocation(instance_id,invocation_id,step_key,action_path,action,target,payload_json) VALUES (?,?,?,?,?,?,?)",
                       (self.instance_id, event.invocation_id, event.step_key, event.action_path,
                        action, target, _json(payload)))
            return self._append(db, event)

    def _match(self, db, event):
        row = self._pending(db)
        if row is None or (row["invocation_id"], row["step_key"], row["action_path"]) != (
                event.invocation_id, event.step_key, event.action_path):
            raise JournalError("Event has no matching unresolved reservation")
        return row

    def _apply_observation(self, db, row, event):
        order_id = _order_id(event.data.get("order_id"))
        snapshot = event.data.get("snapshot")
        status = event.data.get("status")
        if row["order_id"] != order_id or not isinstance(snapshot, dict) or _order_id(snapshot.get("orderId")) != order_id:
            raise JournalError("Snapshot does not match linked order")
        from tradeplans.brokers.schwab.order import _STATUS
        raw_status = snapshot.get("status")
        normalized = _STATUS.get(raw_status)
        if normalized is None:
            raise JournalError("Unknown broker status")
        filled = _integer(snapshot.get("filledQuantity", 0))
        expected_status = "PARTIALLY_FILLED" if normalized.value == "WORKING" and filled else normalized.value
        if status != expected_status:
            raise JournalError("Observation status mismatch")
        requested = _legs(json.loads(row["payload_json"]))
        observed = _legs(snapshot)
        # Match by full leg identity, not array ordering.
        if set(requested) != set(observed):
            raise JournalError("Broker order legs differ from reserved payload")
        ids = {}
        for leg in snapshot["orderLegCollection"]:
            key = (*instrument_key(leg["instrument"]), leg["instruction"], _integer(leg["quantity"], minimum=1))
            leg_id = _integer(leg.get("legId"), minimum=1)
            if leg_id in ids:
                raise JournalError("Duplicate broker leg ID")
            ids[leg_id] = requested.index(key)
        totals = [0] * len(requested)
        activities = snapshot.get("orderActivityCollection", [])
        if not isinstance(activities, list):
            raise JournalError("Invalid execution activity collection")
        for activity in activities:
            if not isinstance(activity, dict) or activity.get("activityType") != "EXECUTION":
                raise JournalError("Unsupported broker activity")
            executions = activity.get("executionLegs")
            if not isinstance(executions, list) or not executions:
                raise JournalError("Missing execution leg evidence")
            for execution in executions:
                if not isinstance(execution, dict):
                    raise JournalError("Invalid execution leg")
                leg_id = _integer(execution.get("legId"), minimum=1)
                if leg_id not in ids:
                    raise JournalError("Unknown execution leg ID")
                totals[ids[leg_id]] += _integer(execution.get("quantity"), minimum=1)
        if len(requested) == 1 and totals[0] != filled:
            raise JournalError("Execution quantity differs from reported fill")
        if filled and not any(totals):
            raise JournalError("Reported fill lacks execution evidence")
        if any(totals) and not filled:
            raise JournalError("Execution evidence conflicts with zero filled quantity")
        if status == "FILLED" and totals != [q for _, _, _, q in requested]:
            raise JournalError("Filled order lacks complete leg evidence")
        for i, (asset, symbol, side, qty) in enumerate(requested):
            previous = db.execute("SELECT filled_quantity FROM broker_fill_projection WHERE account_key=? AND order_id=? AND leg_index=?",
                                  (self.account_key, order_id, i)).fetchone()
            old = previous[0] if previous else 0
            total = totals[i]
            if not old <= total <= qty:
                raise JournalError("Broker cumulative fills regressed or exceed reservation")
            delta = (total - old) * _SIGNS[side]
            if delta:
                db.execute("""INSERT INTO strategy_owned_leg VALUES (?,?,?,?,?)
                    ON CONFLICT(instance_id,target,asset_type,symbol)
                    DO UPDATE SET quantity=quantity+excluded.quantity""",
                           (self.instance_id, row["target"], asset, symbol, delta))
            db.execute("""INSERT INTO broker_fill_projection VALUES (?,?,?,?)
                ON CONFLICT(account_key,order_id,leg_index)
                DO UPDATE SET filled_quantity=excluded.filled_quantity""",
                       (self.account_key, order_id, i, total))

    def reconcile_order(self, transport) -> StrategyEvent:
        """Read a linked terminal order and atomically resolve its reservation.

        The caller supplies an account-bound transport. No broker writes or
        runner continuation occur. Suspension and incomplete rule state remain.
        The execution lock covers both the read and the projection commit.
        """
        self._require_session()
        account = getattr(transport, "_account_hash", None)
        if not isinstance(account, str) or hashlib.sha256(account.encode()).hexdigest() != self.account_key:
            raise JournalError("Reconciliation transport account differs from journal")
        with self._transaction() as db:
            instance = self._instance(db)
            if self._abandoned(db):
                raise JournalError("Instance is permanently abandoned")
            row = self._pending(db)
            if row is None:
                raise JournalError("No unresolved broker invocation")
            if row["order_id"] is None:
                raise JournalError("Unlinked reservation requires operator review")
            order_id = _order_id(row["order_id"])
            identity = {name: row[name] for name in ("invocation_id", "step_key", "action_path")}
            if not db.execute(
                "SELECT 1 FROM broker_order_link WHERE account_key=? AND order_id=? AND instance_id=? AND invocation_id=?",
                (self.account_key, order_id, self.instance_id, row["invocation_id"]),
            ).fetchone():
                raise JournalError("Reservation has no matching broker link")
        snapshot = transport.get_order(order_id)
        from tradeplans.brokers.schwab.order import _STATUS
        status = _STATUS.get(snapshot.get("status")) if isinstance(snapshot, dict) else None
        if status is None or status.value not in _TERMINAL:
            raise JournalError("Reconciliation requires a terminal broker order; no changes committed")
        event = StrategyEvent(kind=EventKind.ORDER_OBSERVED,
            instance_id=self.instance_id, definition_hash=self.definition_hash,
            **identity, data={"order_id": order_id, "status": status.value, "snapshot": snapshot})
        self._check_event(event)
        with self._transaction() as db:
            instance = self._instance(db)
            if self._abandoned(db):
                raise JournalError("Instance is permanently abandoned")
            row = self._match(db, event)
            self._apply_observation(db, row, event)
            self._append(db, event)
            resolved = self._append(db, replace(event, kind=EventKind.ACTION_RESOLVED))
            db.execute("UPDATE action_invocation SET resolved=1 WHERE instance_id=? AND invocation_id=?",
                       (self.instance_id, row["invocation_id"]))
            # A cleanly interrupted instance must not automatically continue
            # after an explicit operator reconciliation either.
            if not instance["suspended"]:
                db.execute("UPDATE strategy_instance SET suspended=1 WHERE instance_id=?", (self.instance_id,))
                self._append(db, StrategyEvent(kind=EventKind.RUN_SUSPENDED,
                    instance_id=self.instance_id, definition_hash=self.definition_hash,
                    step_key=instance["active_step_key"],
                    data={"reason": "Operator reconciled terminal order; explicit disposition required"}))
            return resolved

    def force_resume(self, strategy, *, definition_hash, reconciler):
        """Complete only a proven filled trade followed by a final ADVANCE.

        Validate the pinned plan and broker claims before committing. The
        resume event, local transition and rule completion are atomic; no
        previously executed action is replayed. Caller must hold the lock.
        """
        from uuid import uuid4

        from tradeplans.strategy.core import Advance, Log, Trade
        if definition_hash != self.definition_hash:
            raise JournalError("Strategy definition differs from pinned journal version")
        strategy.validate_rules(check_style=False).raise_for_errors()

        def continuation(db):
            instance = self._instance(db)
            if self._abandoned(db):
                raise JournalError("Instance is permanently abandoned")
            if not instance["suspended"] or self._pending(db):
                raise JournalError("Forced resume requires suspension and no unresolved reservation")
            rules = self._rule_state(db)
            if rules.active is None or rules.active[0] != instance["active_step_key"]:
                raise JournalError("Forced resume requires an incomplete active rule")
            step_key, index = rules.active
            step = strategy.steps.get(step_key)
            if step is None or not 0 <= index < len(step.rules):
                raise JournalError("Invalid pinned active rule")
            rule = step.rules[index]
            if (len(rule.actions) < 2 or not isinstance(rule.actions[-1], Advance)
                    or not isinstance(rule.actions[-2], Trade)
                    or any(not isinstance(action, Log) for action in rule.actions[:-2])
                    or step.destination not in strategy.steps):
                raise JournalError("Forced resume supports a filled trade followed by final ADVANCE only")
            trade = rule.actions[-2]
            prefix = f"{step_key}/rule[{index}]/"
            trade_path = prefix + f"action[{len(rule.actions)-2}]"
            advance_path = prefix + f"action[{len(rule.actions)-1}]"
            invocation = db.execute("""SELECT sequence,data_json FROM strategy_event
                WHERE instance_id=? AND kind='RULE_INVOKED' ORDER BY sequence DESC LIMIT 1""",
                (self.instance_id,)).fetchone()
            rows = db.execute("""SELECT * FROM action_invocation WHERE instance_id=?
                AND step_key=? AND action_path=? AND resolved=1""",
                (self.instance_id, step_key, trade_path)).fetchall()
            if len(rows) != 1 or invocation is None:
                raise JournalError("Missing unique resolved trade evidence")
            row = rows[0]
            if (row["action"], row["target"]) != (trade.verb, trade.target) or row["order_id"] is None:
                raise JournalError("Resolved trade differs from pinned action")
            if not db.execute("""SELECT 1 FROM broker_order_link WHERE account_key=? AND order_id=?
                AND instance_id=? AND invocation_id=?""",
                (self.account_key, row["order_id"], self.instance_id, row["invocation_id"])).fetchone():
                raise JournalError("Missing matching broker link")
            evidence = db.execute("""SELECT kind,sequence,data_json,action_path FROM strategy_event
                WHERE instance_id=? AND invocation_id=? AND kind IN ('ACTION_RESERVED','ACTION_RESOLVED')
                ORDER BY sequence""", (self.instance_id, row["invocation_id"])).fetchall()
            if (len(evidence) != 2 or evidence[0]["kind"] != "ACTION_RESERVED"
                    or evidence[1]["kind"] != "ACTION_RESOLVED"
                    or evidence[0]["sequence"] <= invocation["sequence"]
                    or any(e["action_path"] != trade_path for e in evidence)
                    or json.loads(evidence[1]["data_json"]).get("status") != "FILLED"
                    or json.loads(evidence[1]["data_json"]).get("order_id") != row["order_id"]):
                raise JournalError("Forced resume requires a committed FILLED resolution in the active rule")
            if db.execute("""SELECT 1 FROM strategy_event WHERE instance_id=? AND sequence>?
                AND kind IN ('STEP_ADVANCED','RUN_ABANDONED','RUN_RESUMED')""",
                (self.instance_id, invocation["sequence"])).fetchone():
                raise JournalError("Active rule already advanced or resumed")
            # Only the one known trade may have been reserved in this invocation.
            if db.execute("""SELECT COUNT(*) FROM strategy_event WHERE instance_id=?
                AND sequence>? AND kind='ACTION_RESERVED'""",
                (self.instance_id, invocation["sequence"])).fetchone()[0] != 1:
                raise JournalError("Ambiguous active rule execution history")
            last = db.execute("SELECT MAX(sequence) FROM strategy_event WHERE instance_id=?",
                              (self.instance_id,)).fetchone()[0]
            recovered = RecoveredInstance(self.instance_id, self.definition_hash, step_key, last,
                invoked_rules=tuple(sorted(rules.invoked)), rearmed_rules=tuple(sorted(rules.rearmed)),
                incomplete_rule=rules.active)
            return recovered, step.destination, advance_path, row["invocation_id"], json.loads(invocation["data_json"])

        with self._transaction() as db:
            before = continuation(db)
        discrepancies = tuple(reconciler.reconcile(before[0]))
        if discrepancies:
            raise JournalError("Broker and journal disagree: " + "; ".join(discrepancies))
        with self._transaction() as db:
            current = continuation(db)
            if current != before:
                raise JournalError("Recovery state changed during reconciliation")
            recovered, destination, path, trade_id, rule_data = current
            identity = dict(instance_id=self.instance_id, definition_hash=self.definition_hash,
                            step_key=recovered.active_step_key)
            self._append(db, StrategyEvent(kind=EventKind.RUN_RESUMED, **identity,
                action_path=path, data={"forced": True, "resolved_invocation_id": trade_id}))
            self._append(db, StrategyEvent(kind=EventKind.STEP_ADVANCED, **identity,
                action_path=path, invocation_id=str(uuid4()), data={"destination": destination}))
            self._rule_state(db).apply(EventKind.RULE_COMPLETED, recovered.active_step_key, rule_data)
            self._append(db, StrategyEvent(kind=EventKind.RULE_COMPLETED, **identity, data=rule_data))
            db.execute("UPDATE strategy_instance SET suspended=0,active_step_key=? WHERE instance_id=?",
                       (destination, self.instance_id))

    def _rule_state(self, db):
        state = RuleState()
        for row in db.execute("SELECT kind,step_key,data_json FROM strategy_event WHERE instance_id=? ORDER BY sequence",
                              (self.instance_id,)):
            kind = EventKind(row["kind"])
            if kind in RULE_EVENTS:
                state.apply(kind, row["step_key"], json.loads(row["data_json"]))
        return state

    def append(self, event: StrategyEvent) -> StrategyEvent:
        self._check_event(event)
        if event.kind in (EventKind.ACTION_RESERVED, EventKind.PLAN_VERSION_ACTIVATED, EventKind.RUN_ABANDONED, EventKind.RUN_RESUMED):
            raise JournalError("Use the explicit reservation, activation or abandonment boundary")
        with self._transaction() as db:
            instance = self._instance(db)
            if self._abandoned(db):
                raise JournalError("Instance is permanently abandoned")
            if event.kind in _ORDER_EVENTS:
                row = self._match(db, event)
                if event.kind is EventKind.ORDER_LINKED:
                    order_id = _order_id(event.data.get("order_id"))
                    if row["order_id"] is not None:
                        raise JournalError("Order already linked")
                    if db.execute("SELECT 1 FROM broker_order_link WHERE account_key=? AND order_id=?",
                                  (self.account_key, order_id)).fetchone():
                        raise JournalError("Broker order already attributed")
                    db.execute("INSERT INTO broker_order_link VALUES (?,?,?,?)",
                               (self.account_key, order_id, self.instance_id, event.invocation_id))
                    db.execute("UPDATE action_invocation SET order_id=? WHERE instance_id=? AND invocation_id=?",
                               (order_id, self.instance_id, event.invocation_id))
                else:
                    if event.kind is EventKind.ACTION_RESOLVED:
                        last = db.execute("""SELECT kind,data_json FROM strategy_event
                            WHERE instance_id=? AND invocation_id=? ORDER BY sequence DESC LIMIT 1""",
                                          (self.instance_id, event.invocation_id)).fetchone()
                        if (event.data.get("status") not in _TERMINAL or last is None
                                or last["kind"] != EventKind.ORDER_OBSERVED.value
                                or json.loads(last["data_json"]) != dict(event.data)):
                            raise JournalError("Resolution requires matching recorded terminal observation")
                    self._apply_observation(db, row, event)
                    if event.kind is EventKind.ACTION_RESOLVED:
                        db.execute("UPDATE action_invocation SET resolved=1 WHERE instance_id=? AND invocation_id=?",
                                   (self.instance_id, event.invocation_id))
            elif event.kind in RULE_EVENTS:
                if instance["suspended"] or self._pending(db):
                    raise JournalError("Rule event blocked by suspension or unresolved order")
                if event.kind is not EventKind.RULE_COMPLETED and event.step_key != instance["active_step_key"]:
                    raise JournalError("Rule event belongs to inactive step")
                try:
                    self._rule_state(db).apply(event.kind, event.step_key, event.data)
                except ValueError as exc:
                    raise JournalError(str(exc)) from exc
            elif event.kind in (EventKind.RUN_SHUTDOWN_REQUESTED, EventKind.RUN_SHUTDOWN_COMPLETED):
                # Operator shutdown is observational, not suspension or resolution.
                if event.step_key != instance["active_step_key"]:
                    raise JournalError("Shutdown event belongs to inactive step")
            elif event.kind is EventKind.RUN_SUSPENDED:
                db.execute("UPDATE strategy_instance SET suspended=1 WHERE instance_id=?", (self.instance_id,))
            elif event.kind is EventKind.STEP_ADVANCED:
                destination = event.data.get("destination")
                if instance["suspended"] or self._pending(db) or event.step_key != instance["active_step_key"] or not isinstance(destination, str) or not destination:
                    raise JournalError("Unsafe step transition")
                db.execute("UPDATE strategy_instance SET active_step_key=? WHERE instance_id=?",
                           (destination, self.instance_id))
            else:
                raise JournalError("Durable rule and log continuation not implemented")
            return self._append(db, event)

    def recover(self, instance_id: str) -> RecoveredInstance | None:
        if instance_id != self.instance_id:
            raise JournalError("Recovery identity differs from session")
        with self._transaction() as db:
            if not db.execute("SELECT 1 FROM strategy_instance WHERE instance_id=?", (instance_id,)).fetchone():
                return None
            instance = self._instance(db)
            last = db.execute("SELECT COALESCE(MAX(sequence),0) FROM strategy_event WHERE instance_id=?",
                              (instance_id,)).fetchone()[0]
            unresolved = tuple(r[0] for r in db.execute(
                "SELECT invocation_id FROM action_invocation WHERE instance_id=? AND resolved=0",
                (instance_id,)))
            if self._abandoned(db):
                raise JournalError("Instance is permanently abandoned")
            if instance["suspended"]:
                raise JournalError("Instance is durably suspended")
            rules = self._rule_state(db)
            pending = self._pending(db)
            reservation = None
            if pending is not None:
                if pending["order_id"] is not None and not db.execute(
                    "SELECT 1 FROM broker_order_link WHERE account_key=? AND order_id=? AND instance_id=? AND invocation_id=?",
                    (self.account_key, pending["order_id"], self.instance_id, pending["invocation_id"]),
                ).fetchone():
                    raise JournalError("Reservation has no matching broker link")
                reservation = ReservedOrder(pending["invocation_id"], pending["step_key"],
                                            pending["action_path"], pending["action"], pending["target"],
                                            json.loads(pending["payload_json"]), pending["order_id"])
            return RecoveredInstance(instance_id, self.definition_hash,
                                     instance["active_step_key"], last, unresolved,
                                     tuple(sorted(rules.invoked)), tuple(sorted(rules.rearmed)), rules.active, reservation)

    def events(self) -> tuple[StrategyEvent, ...]:
        with self._transaction() as db:
            self._instance(db)
            return tuple(StrategyEvent(kind=EventKind(r["kind"]), instance_id=self.instance_id,
                                       definition_hash=self.definition_hash, step_key=r["step_key"],
                                       action_path=r["action_path"], invocation_id=r["invocation_id"],
                                       occurred_at=datetime.fromisoformat(r["occurred_at"]),
                                       sequence=r["sequence"], data=json.loads(r["data_json"]))
                         for r in db.execute("SELECT * FROM strategy_event WHERE instance_id=? ORDER BY sequence",
                                             (self.instance_id,)))

    def owned_legs(self, target: str) -> dict[tuple[str, str], int]:
        with self._transaction() as db:
            self._instance(db)
            return self._owned(db, target)

    def quantity(self, instruction: OrderInstruction, context: ExecutionContext) -> int:
        if context.instance_id != self.instance_id or context.definition_hash != self.definition_hash:
            raise JournalError("Ownership request identity differs")
        position = instruction.position
        with self._transaction() as db:
            instance = self._instance(db)
            if instance["suspended"] or self._pending(db) or instance["active_step_key"] != context.step_key:
                raise JournalError("Ownership not available for a new action")
            owned = self._owned(db, position.alias)
            if isinstance(position, EquityPosition):
                key = ("EQUITY", position.symbol.name)
                if set(owned) != {key}:
                    raise JournalError("No unambiguous owned equity position")
                return owned[key]
            if isinstance(position, OptionsPosition):
                expected = {("OPTION", leg.contract.name): (leg.ratio if leg.side is LegSide.BUY else -leg.ratio)
                            for leg in position.legs}
                if len(expected) != len(position.legs) or set(owned) != set(expected):
                    raise JournalError("Incomplete or mismatched owned option legs")
                units = {owned[key] // ratio for key, ratio in expected.items()}
                if len(units) != 1 or any(owned[key] % ratio for key, ratio in expected.items()) or min(units) <= 0:
                    raise JournalError("Owned option legs are not a balanced spread")
                return units.pop()
            raise JournalError("Unsupported owned position")

    def cancel_target(self, instruction: OrderInstruction, context: ExecutionContext) -> int:
        raise JournalError("Cancellation continuation is not implemented")
