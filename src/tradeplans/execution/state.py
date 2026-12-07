"""Execution event contracts, diagnostic output, and journal boundary.

StdoutJournal is explicitly non-durable. A future SQLiteJournal must commit
events and order reservations atomically before broker side effects.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace
import json
import sys
from datetime import datetime, timezone
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping, TextIO


class EventKind(str, Enum):
    """Durable event kinds needed for rule replay and broker reconciliation."""

    PLAN_VERSION_ACTIVATED = "PLAN_VERSION_ACTIVATED"
    RULE_INVOKED = "RULE_INVOKED"
    RULE_COMPLETED = "RULE_COMPLETED"
    CONDITION_FALSE_OBSERVED = "CONDITION_FALSE_OBSERVED"
    ACTION_REARMED = "ACTION_REARMED"
    POSITION_ADOPTED = "POSITION_ADOPTED"
    ACTION_RESERVED = "ACTION_RESERVED"
    ORDER_LINKED = "ORDER_LINKED"
    ORDER_OBSERVED = "ORDER_OBSERVED"
    ACTION_RESOLVED = "ACTION_RESOLVED"
    STEP_ADVANCED = "STEP_ADVANCED"
    RUN_SUSPENDED = "RUN_SUSPENDED"
    RUN_RESUMED = "RUN_RESUMED"
    RUN_ABANDONED = "RUN_ABANDONED"
    RUN_SHUTDOWN_REQUESTED = "RUN_SHUTDOWN_REQUESTED"
    RUN_SHUTDOWN_COMPLETED = "RUN_SHUTDOWN_COMPLETED"
    LOG_EMITTED = "LOG_EMITTED"
    SIMULATED_ORDER = "SIMULATED_ORDER"
    SNAPSHOT_REPLAYED = "SNAPSHOT_REPLAYED"
    PLAYBACK_FINISHED = "PLAYBACK_FINISHED"


@dataclass(frozen=True, kw_only=True)
class StrategyEvent:
    """One immutable event. Sequence is assigned only after a journal commit.

    Paths identify rules/actions in the *pinned* strategy definition. Event
    data is a shallow frozen mapping of scalar/JSON-compatible values; a
    concrete SQLite journal must validate and serialize its full contents.
    """

    kind: EventKind
    instance_id: str
    definition_hash: str
    step_key: str | None = None
    action_path: str | None = None
    invocation_id: str | None = None
    data: Mapping[str, Any] = field(default_factory=dict)
    occurred_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    sequence: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, EventKind):
            raise TypeError("kind must be an EventKind")
        for name in ("instance_id", "definition_hash"):
            value = getattr(self, name)
            if type(value) is not str or not value.strip():
                raise ValueError(f"{name} must be a nonempty string")
        for name in ("step_key", "action_path", "invocation_id"):
            value = getattr(self, name)
            if value is not None and (type(value) is not str or not value.strip()):
                raise ValueError(f"{name} must be a nonempty string when supplied")
        if not isinstance(self.occurred_at, datetime) or self.occurred_at.tzinfo is None or self.occurred_at.utcoffset() is None:
            raise ValueError("occurred_at must be a timezone-aware datetime")
        if self.sequence is not None and (type(self.sequence) is not int or self.sequence < 1):
            raise ValueError("sequence must be a positive integer when assigned")
        if not isinstance(self.data, Mapping):
            raise TypeError("event data must be a mapping")
        object.__setattr__(self, "data", MappingProxyType(dict(self.data)))


class Journal(ABC):
    """Append-only event sink; implementations declare durability explicitly.

    A diagnostic implementation can acknowledge output, not persistence.
    Production execution requires durable=True and atomic reservation writes;
    an append acknowledgment alone never authorizes a broker request.
    """

    durable: bool = False

    @abstractmethod
    def append(self, event: StrategyEvent) -> StrategyEvent:
        """Append an event and return it with an assigned sequence.

        Non-durable journals assign only ephemeral sequences.
        """
        raise NotImplementedError


def append_checked(journal: Journal, event: StrategyEvent) -> StrategyEvent:
    """Append and validate the journal's acknowledgment (durability is separate).

    Both runner and concrete orders use this boundary. A diagnostic journal
    may acknowledge output, but it cannot authorize external broker effects.
    """
    if not isinstance(event, StrategyEvent):
        raise TypeError("emit_event requires a StrategyEvent")
    if journal is None:
        raise RuntimeError("No execution journal configured")
    committed = journal.append(event)
    if (
        not isinstance(committed, StrategyEvent)
        or committed.sequence is None
        or committed.instance_id != event.instance_id
        or committed.definition_hash != event.definition_hash
        or committed.kind is not event.kind
        or committed.action_path != event.action_path
        or committed.invocation_id != event.invocation_id
        or committed.step_key != event.step_key
        or dict(committed.data) != dict(event.data)
    ):
        raise RuntimeError("Journal did not acknowledge the expected event")
    return committed


class StdoutJournal(Journal):
    """Diagnostic JSON stream, NEVER a durable order journal.

    Pretty printing is optional; compact output preserves JSON Lines.

    The sequence counter is local to this process and disappears on restart.
    Use only for observing/testing decisions, not for authorizing broker calls
    or reconstructing strategy state.
    """

    def __init__(self, stream: TextIO | None = None, *, pretty: bool = False) -> None:
        self.stream = stream
        self.pretty = pretty
        self._sequences: dict[str, int] = {}

    def append(self, event: StrategyEvent) -> StrategyEvent:
        if not isinstance(event, StrategyEvent):
            raise TypeError("append requires StrategyEvent")
        if event.sequence is not None:
            raise ValueError("StdoutJournal assigns its own ephemeral sequence")

        sequence = self._sequences.get(event.instance_id, 0) + 1
        emitted = replace(event, sequence=sequence)
        message = json.dumps({
            "occurred_at": emitted.occurred_at.isoformat(),
            "instance_id": emitted.instance_id,
            "definition_hash": emitted.definition_hash,
            "sequence": sequence,
            "kind": emitted.kind.value,
            "step_key": emitted.step_key,
            "action_path": emitted.action_path,
            "invocation_id": emitted.invocation_id,
            "data": dict(emitted.data),
        }, allow_nan=False, indent=2 if self.pretty else None,
           separators=None if self.pretty else (",", ":"))
        stream = self.stream if self.stream is not None else sys.stdout
        stream.write(message + "\n")
        stream.flush()
        self._sequences[event.instance_id] = sequence
        return emitted
