"""Network-free event and journal boundary tests."""
import io
import json
import unittest
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timezone
from unittest.mock import Mock

from tradeplans.execution import EventKind, Journal, StdoutJournal, StrategyEvent, StrategyRunner
from tradeplans.strategy.loader import YamlDocumentLoader


PLAN = """
strategy:
  id: journal_demo
  name: Journal demo
  streams:
    quote0: {source: "SCHWAB:SPY", timeframe: quote}
  positions:
    shares: {type: EQUITY, symbol: SPY}
  entry: start
  steps:
    start:
      destination: done
      rules:
        - repeat: ONCE
          when: true
          actions: [{action: LOG, message: "hello"}]
    done:
      rules: []
"""


def event(**changes):
    values = {
        "kind": EventKind.ACTION_RESERVED,
        "instance_id": "instance-123",
        "definition_hash": "sha256:abc123",
        "step_key": "start",
        "action_path": "start/rule[0]/action[0]",
        "invocation_id": "inv-1",
        "data": {"order": "BUY", "size": 2},
    }
    values.update(changes)
    return StrategyEvent(**values)


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.strategy = YamlDocumentLoader().load(PLAN)

    def test_stdout_journal_writes_json_lines_and_ephemeral_sequences(self):
        stream = io.StringIO()
        journal = StdoutJournal(stream)
        self.assertFalse(journal.durable)
        first = journal.append(event())
        second = journal.append(event(kind=EventKind.LOG_EMITTED, data={"message": "hello"}))
        other = journal.append(event(instance_id="other"))
        self.assertEqual((first.sequence, second.sequence, other.sequence), (1, 2, 1))
        self.assertIsNone(event().sequence)
        lines = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]["kind"], "ACTION_RESERVED")
        self.assertEqual(lines[0]["instance_id"], "instance-123")
        self.assertEqual(lines[0]["data"], {"order": "BUY", "size": 2})
        self.assertEqual(lines[1]["sequence"], 2)
        self.assertEqual(lines[2]["sequence"], 1)
        # The writer has no stable state after a restart.
        self.assertEqual(StdoutJournal(io.StringIO()).append(event()).sequence, 1)

    def test_pretty_stdout_journal_preserves_event_fields(self):
        stream = io.StringIO()
        journal = StdoutJournal(stream, pretty=True)
        journal.append(event())
        output = stream.getvalue()
        self.assertIn('\n  "kind": "ACTION_RESERVED",\n', output)
        self.assertEqual(json.loads(output)["data"], {"order": "BUY", "size": 2})

    def test_runner_can_emit_diagnostic_event_without_pretending_durability(self):
        stream = io.StringIO()
        journal = StdoutJournal(stream)
        runner = StrategyRunner(self.strategy, journal=journal)
        acknowledged = runner.emit_event(event(kind=EventKind.LOG_EMITTED))
        self.assertEqual(acknowledged.sequence, 1)
        self.assertFalse(journal.durable)
        self.assertEqual(json.loads(stream.getvalue())["kind"], "LOG_EMITTED")

    def test_stdout_writer_fails_on_non_serializable_payload(self):
        stream = io.StringIO()
        journal = StdoutJournal(stream)
        with self.assertRaises(TypeError):
            journal.append(event(data={"invalid": object()}))
        with self.assertRaises(ValueError):
            journal.append(event(data={"invalid": float("nan")}))
        self.assertEqual(stream.getvalue(), "")
        self.assertEqual(journal.append(event()).sequence, 1)

    def test_stdout_journal_does_not_acknowledge_output_failure(self):
        class BrokenStream:
            def write(self, value):
                raise OSError("stdout closed")

            def flush(self):
                pass

        journal = StdoutJournal(BrokenStream())
        with self.assertRaisesRegex(OSError, "stdout closed"):
            journal.append(event())

    def test_diagnostic_journal_cannot_authorize_order_submission(self):
        from tradeplans.strategy.core import Buy, OrderKind, OrderSpec, TimeInForce
        stream = io.StringIO()
        factory = Mock()
        runner = StrategyRunner(self.strategy, journal=StdoutJournal(stream), order_factory=factory)
        action = Buy(target="shares", sizing=1, order=OrderSpec(OrderKind.MARKET, TimeInForce.DAY))
        from tradeplans.execution.action import bind_action
        with self.assertRaisesRegex(RuntimeError, "durable journal"):
            runner.act(bind_action(action))
        factory.assert_not_called()
        records = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual([row["kind"] for row in records], ["RUN_SUSPENDED"])

    def test_cannot_instantiate_unimplemented_journal(self):
        with self.assertRaises(TypeError):
            Journal()

    def test_event_is_immutable_and_timezone_aware(self):
        e = event()
        self.assertIsNone(e.sequence)
        self.assertEqual(e.occurred_at.utcoffset().total_seconds(), 0)
        with self.assertRaises(FrozenInstanceError):
            e.kind = EventKind.STEP_ADVANCED
        with self.assertRaises(TypeError):
            e.data["size"] = 100

    def test_event_validation(self):
        invalid = (
            {"kind": "ACTION_RESERVED"},
            {"instance_id": ""},
            {"definition_hash": ""},
            {"step_key": ""},
            {"action_path": ""},
            {"invocation_id": ""},
            {"occurred_at": datetime(2026, 12, 2)},
            {"sequence": 0},
            {"data": []},
        )
        for fields in invalid:
            with self.subTest(fields=fields), self.assertRaises((ValueError, TypeError)):
                event(**fields)

    def test_default_journal_is_fresh_and_non_durable(self):
        first, second = StrategyRunner(self.strategy), StrategyRunner(self.strategy)
        self.assertIsInstance(first.journal, StdoutJournal)
        self.assertIsNot(first.journal, second.journal)
        self.assertFalse(first.journal.durable)

    def test_explicit_none_journal_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "requires a journal"):
            StrategyRunner(self.strategy, journal=None)

    def test_default_runner_records_rule_lifecycle(self):
        from contextlib import redirect_stdout
        stream = io.StringIO()
        runner = StrategyRunner(self.strategy)
        with redirect_stdout(stream):
            runner.update({})
        records = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual([row["kind"] for row in records], ["RULE_INVOKED", "RULE_COMPLETED"])
        self.assertEqual([row["sequence"] for row in records], [1, 2])
        self.assertTrue(all(row["instance_id"] == runner.instance_id for row in records))

    def test_advance_records_the_actual_action_identity(self):
        source = PLAN.replace('{action: LOG, message: "hello"}', '{action: ADVANCE}')
        strategy = YamlDocumentLoader().load(source)
        stream = io.StringIO()
        runner = StrategyRunner(strategy, journal=StdoutJournal(stream))
        runner.update({})
        records = [json.loads(line) for line in stream.getvalue().splitlines()]
        invoked, advanced, completed = records
        self.assertEqual(advanced["kind"], "STEP_ADVANCED")
        self.assertEqual(advanced["action_path"], "start/rule[0]/action[0]")
        self.assertTrue(advanced["invocation_id"])
        self.assertIsNone(invoked["action_path"])
        self.assertIsNone(completed["action_path"])
        self.assertEqual(completed["step_key"], "start")

    def test_emit_calls_journal_exactly_once(self):
        e = event()
        committed = replace(e, sequence=1)
        journal = Mock(spec=Journal)
        journal.append.return_value = committed
        runner = StrategyRunner(self.strategy, journal=journal)
        self.assertIs(runner.emit_event(e), committed)
        journal.append.assert_called_once_with(e)

    def test_emit_rejects_uncommitted_or_mismatched_acknowledgement(self):
        e = event()
        journal = Mock(spec=Journal)
        runner = StrategyRunner(self.strategy, journal=journal)
        for result in (
            None,
            e,  # No sequence means not committed.
            replace(e, sequence=1, instance_id="somebody-else"),
            replace(e, sequence=1, kind=EventKind.ORDER_OBSERVED),
            replace(e, sequence=1, data={"order": "SELL"}),
        ):
            with self.subTest(result=result):
                journal.append.return_value = result
                with self.assertRaisesRegex(RuntimeError, "did not acknowledge"):
                    runner.emit_event(e)

    def test_journal_error_propagates_without_fallback(self):
        journal = Mock(spec=Journal)
        journal.append.side_effect = OSError("disk full")
        runner = StrategyRunner(self.strategy, journal=journal)
        with self.assertRaisesRegex(OSError, "disk full"):
            runner.emit_event(event())


if __name__ == "__main__":
    unittest.main()
