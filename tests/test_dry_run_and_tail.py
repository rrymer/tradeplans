"""Dry run and journal reader integration tests without broker credentials."""
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tradeplans.cli.main import main
from tradeplans.store import database
from tradeplans.store.journal import SQLiteJournal
from tradeplans.store.journal_reader import read_events, tail_task
from tradeplans.execution.state import EventKind, StrategyEvent

PLAN = """strategy:
  id: simulation
  name: Simulation
  streams:
    quote0: {source: "SCHWAB:SPY", timeframe: quote}
  positions:
    shares: {type: EQUITY, symbol: SPY}
  entry: enter
  steps:
    enter:
      destination: done
      rules:
        - repeat: ONCE
          when: {op: "*"}
          actions:
            - {action: BUY, target: shares, sizing: 1, order: {type: MARKET, tif: DAY}}
            - {action: CLOSE, target: shares, order: {type: MARKET, tif: DAY}}
            - {action: ADVANCE}
    done:
      rules: []
"""


class DryRunTests(unittest.TestCase):
    def test_synthetic_round_trip(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "plan.yaml"
            path.write_text(PLAN, encoding="utf-8")
            with (patch("tradeplans.conf.ensure_config_file"),
                  patch("tradeplans.brokers.schwab.transport.SchwabHTTPTransport") as transport,
                  patch("tradeplans.store.database.connect") as connect,
                  redirect_stdout(StringIO()) as out, redirect_stderr(StringIO())):
                self.assertEqual(main(["strategy", "run", str(path), "--dry-run", "--once"]), 0)
            transport.assert_not_called()
            connect.assert_not_called()
        events = [json.loads(line) for line in out.getvalue().splitlines()]
        orders = [e["data"] for e in events if e["kind"] == "SIMULATED_ORDER"]
        self.assertEqual([o["quantity_after"] for o in orders], [1, 0])
        self.assertEqual(events[-1]["kind"], "PLAYBACK_FINISHED")
        self.assertEqual([e["sequence"] for e in events], list(range(1, len(events)+1)))

    def test_submit_conflicts_with_dry_run(self):
        with self.assertRaises(SystemExit):
            main(["strategy", "run", "plan.yaml", "--dry-run", "--submit"])


class TailTests(unittest.TestCase):
    def test_read_and_follow_while_writer_session_held(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "test.sqlite3"
            with patch.object(database, "legacy_db_path", return_value=path.with_suffix(".legacy")):
                with SQLiteJournal("instance", "hash", "account", path=path) as journal:
                    journal.activate("enter")
                    self.assertEqual(read_events("instance", path=path)[0]["sequence"], 1)
                    task = tail_task("instance", path=path, lines=0, follow=True)
                    with redirect_stdout(StringIO()) as out:
                        self.assertFalse(task.update())
                        journal.append(StrategyEvent(kind=EventKind.RUN_SUSPENDED,
                            instance_id="instance", definition_hash="hash", step_key="enter",
                            data={"reason": "test"}))
                        self.assertFalse(task.update())
                        self.assertFalse(task.update())
                    events = [json.loads(line) for line in out.getvalue().splitlines()]
                    self.assertEqual([e["sequence"] for e in events], [2])
                    self.assertEqual(events[0]["data"]["reason"], "test")
                    self.assertEqual(read_events("instance", path=path, lines=1)[0]["sequence"], 2)

    def test_global_tail_follows_new_instances_without_repeating_sequences(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "test.sqlite3"
            with patch.object(database, "legacy_db_path", return_value=path.with_suffix(".legacy")):
                with SQLiteJournal("first", "hash1", "account", path=path) as journal:
                    journal.activate("enter")
                    task = tail_task(path=path, lines=0, follow=True)
                    with redirect_stdout(StringIO()) as out:
                        self.assertFalse(task.update())
                        journal.append(StrategyEvent(kind=EventKind.RUN_SUSPENDED,
                            instance_id="first", definition_hash="hash1", step_key="enter",
                            data={"reason": "test"}))
                        self.assertFalse(task.update())
                with SQLiteJournal("second", "hash2", "account", path=path) as journal:
                    journal.activate("enter")
                    with redirect_stdout(out):
                        self.assertFalse(task.update())
                        self.assertFalse(task.update())
                    events = [json.loads(line) for line in out.getvalue().splitlines()]
                    self.assertEqual([(e["instance_id"], e["sequence"]) for e in events],
                                     [("first", 2), ("second", 1)])
                    self.assertLess(events[0]["journal_cursor"], events[1]["journal_cursor"])
                    recent = read_events(path=path, lines=2)
                    self.assertEqual(recent, events)
                    self.assertEqual(read_events("second", path=path)[0]["sequence"], 1)
                    self.assertEqual(read_events(path=path, after=events[-1]["journal_cursor"]), [])
                    with (patch("tradeplans.conf.ensure_config_file"),
                          redirect_stdout(StringIO()) as cli_out):
                        self.assertEqual(main(["db", "tail", "--source", str(path), "-n", "2"]), 0)
                    self.assertEqual([json.loads(line) for line in cli_out.getvalue().splitlines()], events)

    def test_missing_database_not_created(self):
        import sqlite3
        with TemporaryDirectory() as root:
            path = Path(root) / "missing.sqlite3"
            with self.assertRaises(sqlite3.Error):
                read_events("instance", path=path)
            self.assertFalse(path.exists())
