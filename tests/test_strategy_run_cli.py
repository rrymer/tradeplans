"""Diagnostic strategy CLI tests, with no broker or database access."""
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tradeplans.cli.main import main

PLAN = """strategy:
  id: diagnostic
  name: diagnostic
  version: 1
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
            - {action: LOG, message: "hello"}
            - {action: ADVANCE}
    done:
      rules: []
"""


class StrategyRunTests(unittest.TestCase):
    def test_diagnostic_local_control_flow(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "plan.yaml"
            path.write_text(PLAN, encoding="utf-8")
            with (patch("tradeplans.conf.ensure_config_file"),
                  patch("tradeplans.monitoring.strategy.schwab_snapshot", return_value={}) as snapshot,
                  redirect_stdout(StringIO()) as out):
                self.assertEqual(main(["strategy", "run", str(path), "--once"]), 0)
            snapshot.assert_called_once()
            self.assertIn('"message": "hello"', out.getvalue())
            self.assertIn('"step": "done"', out.getvalue())
            self.assertIn('"kind": "RULE_INVOKED"', out.getvalue())
            self.assertIn('"kind": "RULE_COMPLETED"', out.getvalue())
            self.assertIn('\n  "action_path": "enter/rule[0]/action[1]"', out.getvalue())
            self.assertIn('\n  "kind": "PLAN_VERSION_ACTIVATED"', out.getvalue())

    def test_trade_stops_without_submission(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "plan.yaml"
            path.write_text(PLAN.replace('{action: LOG, message: "hello"}',
                                         '{action: BUY, target: shares, sizing: 1}'), encoding="utf-8")
            with (patch("tradeplans.conf.ensure_config_file"),
                  patch("tradeplans.monitoring.strategy.schwab_snapshot", return_value={}),
                  patch("tradeplans.brokers.schwab.orders.submit_order") as submit,
                  patch("tradeplans.store.database.connect") as connect,
                  redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors):
                self.assertEqual(main(["strategy", "run", str(path), "--once"]), 1)
            submit.assert_not_called()
            connect.assert_not_called()
            self.assertIn("no order submitted", errors.getvalue())

    def test_missing_submit_plan_rejected_before_setup(self):
        with (patch("tradeplans.conf.ensure_config_file") as config,
              patch("tradeplans.cli.dispatcher.build_task") as build,
              redirect_stderr(StringIO())):
            self.assertEqual(main(["strategy", "run", "missing.yaml", "--submit"]), 1)
        config.assert_not_called()
        build.assert_not_called()

    def test_submit_routes_to_durable_mode(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "plan.yaml"
            path.write_text(PLAN, encoding="utf-8")
            with (patch("tradeplans.conf.ensure_config_file"),
                  patch("tradeplans.cli.commands.strategy.run_live", return_value=0) as run,
                  patch("tradeplans.cli.dispatcher.build_task") as build):
                self.assertEqual(main(["strategy", "run", str(path), "--submit"]), 0)
            self.assertTrue(run.call_args.args[0].submit)
            build.assert_not_called()

    def test_adopt_only_is_not_a_cli_mode(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as exc:
            main(["strategy", "run", "plan.yaml", "--adopt-only"])
        self.assertEqual(exc.exception.code, 2)

    def test_dry_run_and_submit_are_mutually_exclusive(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as exc:
            main(["strategy", "run", "plan.yaml", "--dry-run", "--submit"])
        self.assertEqual(exc.exception.code, 2)

    def test_force_requires_resume_and_submit(self):
        for args in (["--force"], ["--submit", "--force"], ["--resume", "instance", "--force"], ["--list", "--force"]):
            with self.subTest(args=args), redirect_stderr(StringIO()) as errors:
                self.assertEqual(main(["strategy", "run", *args]), 1)
                self.assertIn("--force requires --resume and --submit", errors.getvalue())

    def test_resume_requires_submit(self):
        with (patch("tradeplans.conf.ensure_config_file") as config,
              redirect_stderr(StringIO()) as errors):
            self.assertEqual(main(["strategy", "run", "plan.yaml", "--resume", "instance"]), 1)
        config.assert_not_called()
        self.assertIn("requires --submit", errors.getvalue())

    def test_named_plan_path_is_accepted(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "plan.yaml"
            path.write_text(PLAN, encoding="utf-8")
            with (patch("tradeplans.conf.ensure_config_file"),
                  patch("tradeplans.cli.commands.strategy.run_live", return_value=0) as run):
                self.assertEqual(main(["strategy", "run", "--plan", str(path), "--submit"]), 0)
            self.assertEqual(run.call_args.args[0].path, str(path))

    def test_conflicting_plan_paths_are_rejected(self):
        with (patch("tradeplans.conf.ensure_config_file") as config,
              redirect_stderr(StringIO()) as errors):
            self.assertEqual(main(["strategy", "run", "a.yaml", "--plan", "b.yaml", "--dry-run"]), 1)
        config.assert_not_called()
        self.assertIn("Conflicting strategy YAML paths", errors.getvalue())

    def test_non_live_option_runs_resolve_contracts(self):
        from datetime import datetime, timezone
        from decimal import Decimal
        from tradeplans.strategy.contracts import Option, Equity
        name = "IBIT  261231P00025000"
        contract = Option(name=name, underlying=Equity("IBIT"),
            expiration=datetime(2026, 12, 31, 21, tzinfo=timezone.utc),
            strike=Decimal("25"), right=Option.Right.PUT, multiplier=Decimal("100"),
            settlement_type=Option.Settlement.PHYSICAL, exercise_type=Option.Exercise.AMERICAN)
        source = PLAN.replace("SCHWAB:SPY", f"SCHWAB:{name}").replace("shares: {type: EQUITY, symbol: SPY}", """long_put:
      type: OPTIONS
      legs:
        - {side: BUY, underlying: IBIT, right: PUT, strike: 25, expiration: "2026-12-31", ratio: 1}""")
        with TemporaryDirectory() as root:
            path = Path(root) / "plan.yaml"
            path.write_text(source, encoding="utf-8")
            for flags in ([], ["--dry-run"]):
                with (self.subTest(flags=flags),
                      patch("tradeplans.conf.ensure_config_file"),
                      patch("tradeplans.brokers.schwab.contracts.resolve_option", return_value=contract) as resolve,
                      patch("tradeplans.monitoring.strategy.schwab_snapshot", return_value={}),
                      patch("tradeplans.execution.simulation.schwab_snapshot", return_value={}),
                      patch("tradeplans.brokers.schwab.transport.SchwabHTTPTransport") as transport,
                      redirect_stdout(StringIO()), redirect_stderr(StringIO())):
                    self.assertEqual(main(["strategy", "run", "--plan", str(path), "--once", *flags]), 0)
                    resolve.assert_called_once_with(name)
                    transport.assert_not_called()

    def test_diagnostic_option_adoption_is_transient(self):
        from datetime import datetime, timezone
        from decimal import Decimal
        from tradeplans.strategy.contracts import Option, Equity
        name = "IBIT  261231P00025000"
        contract = Option(name=name, underlying=Equity("IBIT"),
            expiration=datetime(2026, 12, 31, 21, tzinfo=timezone.utc),
            strike=Decimal("25"), right=Option.Right.PUT, multiplier=Decimal("100"),
            settlement_type=Option.Settlement.PHYSICAL, exercise_type=Option.Exercise.AMERICAN)
        source = PLAN.replace("SCHWAB:SPY", f"SCHWAB:{name}").replace("shares: {type: EQUITY, symbol: SPY}", """long_put:
      type: OPTIONS
      legs:
        - {side: BUY, underlying: IBIT, right: PUT, strike: 25, expiration: "2026-12-31", ratio: 1}""")
        source = source.replace('when: {op: "*"}', """when: {op: AND, args: [
            {op: "==", args: [{ref: positions.long_put.quantity}, 0]},
            {op: ">=", args: [{ref: account.positions.long_put.quantity}, 4]}]}""")
        source = source.replace('{action: LOG, message: "hello"}',
                                '{action: ADOPT, target: long_put, quantity: 4, on_failure: SUSPEND}')
        with TemporaryDirectory() as root:
            path = Path(root) / "plan.yaml"
            path.write_text(source, encoding="utf-8")
            holdings = [{"securitiesAccount": {"positions": [
                {"instrument": {"assetType": "OPTION", "symbol": name},
                 "longQuantity": 4, "shortQuantity": 0}]}}]
            with (patch("tradeplans.conf.ensure_config_file"),
                  patch("tradeplans.brokers.schwab.contracts.resolve_option", return_value=contract),
                  patch("tradeplans.brokers.schwab.api.get_positions", return_value=holdings),
                  patch("tradeplans.brokers.schwab.api.account_numbers", return_value="account"),
                  patch("tradeplans.brokers.schwab.api.get_account_orders", return_value=[]),
                  patch("tradeplans.store.database.connect") as connect,
                  patch("tradeplans.brokers.schwab.transport.SchwabHTTPTransport") as transport,
                  redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as errors):
                self.assertEqual(main(["strategy", "run", str(path), "--once"]), 0)
            self.assertIn('"kind": "RULE_INVOKED"', out.getvalue())
            self.assertIn('"kind": "POSITION_ADOPTED"', out.getvalue())
            self.assertIn('"durable": false', out.getvalue())
            self.assertIn('"kind": "RULE_COMPLETED"', out.getvalue())
            self.assertIn('"step": "done"', out.getvalue())
            self.assertEqual(errors.getvalue(), "")
            connect.assert_not_called()
            transport.assert_not_called()
