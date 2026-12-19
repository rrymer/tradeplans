"""Durable adoption without broker writes."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tradeplans.execution.adoption import AccountAdopter
from tradeplans.execution.startup import StrategyRunnerStartup
from tradeplans.execution.state import EventKind
from tradeplans.store.journal import SQLiteJournal, JournalError
from tradeplans.strategy.loader import YamlDocumentLoader

PLAN = """
strategy:
  id: adopt_test
  name: Adoption test
  streams:
    quote0: {source: "SCHWAB:SPY", timeframe: quote}
  positions:
    shares: {type: EQUITY, symbol: SPY}
  entry: enter
  steps:
    enter:
      destination: manage
      rules:
        - repeat: ONCE
          when: {op: ">=", args: [{ref: account.positions.shares.quantity}, 1]}
          actions:
            - {action: ADOPT, target: shares, quantity: 1}
            - {action: ADVANCE}
    manage:
      destination: done
      rules:
        - repeat: ONCE
          when: {op: "=", args: [{ref: positions.shares.quantity}, 0]}
          actions:
            - {action: ADVANCE}
    done:
      rules: []
"""


class AdoptionTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "state.sqlite3"
        self.plan = YamlDocumentLoader().load(PLAN)
        for target, kwargs in (
            ("tradeplans.store.database.legacy_db_path", {"return_value": self.path.with_suffix(".legacy")}),
            ("tradeplans.execution.adoption.api.get_account_orders", {"return_value": []}),
            ("tradeplans.execution.adoption.api.get_positions", {"return_value": [
                {"securitiesAccount": {"positions": [
                    {"instrument": {"assetType": "EQUITY", "symbol": "SPY"},
                     "longQuantity": 1, "shortQuantity": 0}]}}]}),
        ):
            guard = patch(target, **kwargs)
            guard.start()
            self.addCleanup(guard.stop)

    def session(self, instance):
        return SQLiteJournal(instance, "hash", "account", path=self.path)

    def start(self, journal):
        service = AccountAdopter(self.plan, journal, "account")
        runner = StrategyRunnerStartup(journal, service).start(
            journal.instance_id, strategy=self.plan, definition_hash="hash",
            event_journal=journal, observations=service.snapshot)
        runner.adopter = service
        return runner

    def test_adopt_and_resume(self):
        with self.session("first") as journal:
            runner = self.start(journal)
            self.assertEqual(runner.adopter.snapshot()["positions.shares.quantity"], 0)
            runner.update()
            self.assertEqual(runner.active_step_key, "manage")
            self.assertEqual(journal.owned_legs("shares"), {("EQUITY", "SPY"): 1})
            self.assertEqual(sum(e.kind is EventKind.POSITION_ADOPTED for e in journal.events()), 1)
        with self.session("first") as journal:
            service = AccountAdopter(self.plan, journal, "account")
            runner = StrategyRunnerStartup(journal, service).resume(
                "first", strategy=self.plan, definition_hash="hash",
                event_journal=journal, observations=service.snapshot)
            self.assertEqual(runner.active_step_key, "manage")
            self.assertEqual(service.snapshot()["positions.shares.quantity"], 1)

    def test_double_adoption_rejected(self):
        with self.session("first") as journal:
            self.start(journal).update()
        with self.session("second") as journal:
            runner = self.start(journal)
            with self.assertRaisesRegex(JournalError, "Insufficient"):
                runner.update()
            self.assertEqual(journal.owned_legs("shares"), {})
            self.assertTrue(runner.suspended)

    def test_external_sale_detected(self):
        with self.session("first") as journal:
            runner = self.start(journal)
            runner.update()
            with patch("tradeplans.execution.adoption.api.get_positions",
                       return_value=[{"securitiesAccount": {"positions": []}}]):
                with self.assertRaisesRegex(JournalError, "differ"):
                    runner.update()

    def test_invalid_quantity(self):
        with self.assertRaises(ValueError):
            YamlDocumentLoader().load(PLAN.replace("quantity: 1}", "quantity: 0}"))


    def test_dynamic_adoption_caps_quantity(self):
        self.plan = YamlDocumentLoader().load(PLAN.replace("  positions:", "  parameters: {target_quantity: 4}\n  positions:").replace(
            "quantity: 1}", 'quantity: {op: MIN, args: [{ref: parameters.target_quantity}, {ref: account.positions.shares.quantity}]}}'))
        with patch("tradeplans.execution.adoption.api.get_positions", return_value=[
                {"securitiesAccount": {"positions": [
                    {"instrument": {"assetType": "EQUITY", "symbol": "SPY"},
                     "longQuantity": 6, "shortQuantity": 0}]}}]):
            with self.session("first") as journal:
                self.start(journal).update()
                self.assertEqual(journal.owned_legs("shares"), {("EQUITY", "SPY"): 4})

    def test_transient_adoption_updates_next_snapshot_without_database(self):
        from io import StringIO
        from tradeplans.execution.runner import StrategyRunner
        from tradeplans.execution.state import StdoutJournal
        journal = StdoutJournal(StringIO())
        service = AccountAdopter(self.plan, journal, 'account', instance_id='test', definition_hash='hash')
        runner = StrategyRunner(self.plan, journal=journal, adopter=service, observations=service.snapshot)
        runner.initialize_execution(instance_id='test', definition_hash='hash')
        self.assertEqual(service.snapshot()['positions.shares.quantity'], 0)
        runner.update()
        self.assertEqual(runner.active_step_key, 'manage')
        self.assertEqual(service.snapshot()['positions.shares.quantity'], 1)
        runner.update()
        self.assertEqual(runner.active_step_key, 'manage')
        fresh = AccountAdopter(self.plan, StdoutJournal(StringIO()), 'account', instance_id='other', definition_hash='hash')
        self.assertEqual(fresh.snapshot()['positions.shares.quantity'], 0)
        with patch('tradeplans.execution.adoption.api.get_positions', return_value=[{'securitiesAccount': {'positions': []}}]):
            with self.assertRaisesRegex(JournalError, 'differ'):
                service.snapshot()

    def test_abandon_releases_claim_and_preserves_history(self):
        from tradeplans.execution.state import StrategyEvent
        from tradeplans.store.instances import list_instances
        with self.session("first") as journal:
            self.start(journal).update()
            original = journal.events()
            event = journal.abandon(reason="Replace plan")
            self.assertEqual(event.kind, EventKind.RUN_ABANDONED)
            self.assertEqual(event.sequence, original[-1].sequence + 1)
            self.assertEqual(event.data["released_legs"], [
                {"target": "shares", "asset_type": "EQUITY", "symbol": "SPY", "quantity": 1}])
            self.assertEqual(journal.events()[:-1], original)
            self.assertEqual(journal.owned_legs("shares"), {})
            self.assertEqual(journal.account_owned_legs(), {})
            with self.assertRaisesRegex(JournalError, "already abandoned"):
                journal.abandon()
            with self.assertRaisesRegex(JournalError, "permanently abandoned"):
                journal.recover("first")
            with self.assertRaisesRegex(JournalError, "permanently abandoned"):
                journal.append(StrategyEvent(kind=EventKind.RUN_SUSPENDED,
                    instance_id="first", definition_hash="hash", step_key="manage"))
        self.assertEqual(list_instances(path=self.path)[0].status, "Abandoned")
        with self.session("second") as journal:
            self.start(journal).update()
            self.assertEqual(journal.owned_legs("shares"), {("EQUITY", "SPY"): 1})

    def test_abandon_suspended_failed_adoption(self):
        with self.session("first") as journal:
            self.start(journal).update()
        with self.session("second") as journal:
            with self.assertRaisesRegex(JournalError, "Insufficient"):
                self.start(journal).update()
            self.assertEqual(journal.abandon().data["released_legs"], [])
            self.assertEqual(journal.account_owned_legs(), {("EQUITY", "SPY"): 1})

    def test_abandon_rejects_unresolved_reservation(self):
        from tradeplans.execution.state import StrategyEvent
        with self.session("first") as journal:
            self.start(journal).update()
            journal.reserve_order(StrategyEvent(kind=EventKind.ACTION_RESERVED,
                instance_id="first", definition_hash="hash", step_key="manage",
                action_path="manage/rule[0]/action[0]", invocation_id="pending",
                data={"action": "CLOSE", "target": "shares", "payload": {
                    "orderLegCollection": [{"instruction": "SELL", "quantity": 1,
                        "instrument": {"assetType": "EQUITY", "symbol": "SPY"}}]}}))
            before = journal.events()
            with self.assertRaisesRegex(JournalError, "unresolved"):
                journal.abandon()
            self.assertEqual(journal.events(), before)
            self.assertEqual(journal.owned_legs("shares"), {("EQUITY", "SPY"): 1})

    def test_abandon_cli_requires_lock_and_uses_pinned_definition(self):
        from contextlib import redirect_stdout, redirect_stderr
        from io import StringIO
        from tradeplans.cli.main import main
        from tradeplans.store import database
        with (patch.object(database, "default_db_path", return_value=self.path),
              patch("tradeplans.conf.ensure_config_file"),
              patch("tradeplans.brokers.schwab.api.account_numbers", return_value="account"),
              patch("tradeplans.brokers.schwab.transport.SchwabHTTPTransport") as transport,
              redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as errors):
            with self.session("first") as journal:
                self.start(journal).update()
                self.assertEqual(main(["strategy", "abandon", "first"]), 1)
                self.assertIn("Another execution session", errors.getvalue())
            self.assertEqual(main(["strategy", "abandon", "first", "--reason", "Replace"]), 0)
            self.assertIn('"status": "Abandoned"', out.getvalue())
            transport.assert_not_called()

    def test_etf_holdings_and_conflicting_orders_use_canonical_identity(self):
        instrument = {"assetType": "COLLECTIVE_INVESTMENT", "type": "EXCHANGE_TRADED_FUND",
                      "symbol": "SPY"}
        with patch("tradeplans.execution.adoption.api.get_positions", return_value=[
                {"securitiesAccount": {"positions": [{"instrument": instrument,
                    "longQuantity": 1.0, "shortQuantity": 0.0}]}}]):
            with self.session("etf") as journal:
                runner = self.start(journal)
                runner.update()
                self.assertEqual(journal.owned_legs("shares"), {("EQUITY", "SPY"): 1})
                self.assertEqual(runner.adopter.snapshot()["positions.shares.quantity"], 1)
                with patch("tradeplans.execution.adoption.api.get_account_orders", return_value=[
                        {"status": "WORKING", "orderLegCollection": [{"instrument": instrument}]}]):
                    with self.assertRaisesRegex(JournalError, "Conflicting"):
                        runner.adopter.check_orders()


class SpreadAdoptionTests(TestCase):
    setUp = AdoptionTests.setUp
    session = AdoptionTests.session
    start = AdoptionTests.start
    def spread(self, ratio=1):
        from decimal import Decimal
        from tradeplans.strategy.resolver import ContractResolver
        from tests.test_contract_resolver import contract, NAME
        other = "SPXW  261218P05950000"
        source = PLAN.replace("SCHWAB:SPY", f"SCHWAB:{NAME}").replace(
            "  positions:", f'    quote1: {{source: "SCHWAB:{other}", timeframe: quote}}\n  positions:'
        ).replace("shares: {type: EQUITY, symbol: SPY}", f"""shares:
      type: OPTIONS
      legs:
        - {{symbol: "{NAME}", side: SELL, ratio: {ratio}}}
        - {{symbol: "{other}", side: BUY}}""")
        self.plan = YamlDocumentLoader(resolver=ContractResolver({
            NAME: contract(), other: contract(name=other, strike=Decimal("5950"))
        }.get)).load(source)
        return NAME, other

    def holdings_patch(self, short, long, short_qty=2, long_qty=2):
        return patch("tradeplans.execution.adoption.api.get_positions", return_value=[
            {"securitiesAccount": {"positions": [
                {"instrument": {"assetType": "OPTION", "symbol": short},
                 "longQuantity": 0, "shortQuantity": short_qty},
                {"instrument": {"assetType": "OPTION", "symbol": long},
                 "longQuantity": long_qty, "shortQuantity": 0}]}}])

    def test_spread_adoption_and_recovery(self):
        short, long = self.spread()
        with self.holdings_patch(short, long):
            with self.session("spread") as journal:
                runner = self.start(journal)
                self.assertEqual(runner.adopter.snapshot()["account.positions.shares.quantity"], 2)
                runner.update()
                self.assertEqual(journal.owned_legs("shares"), {
                    ("OPTION", short): -1, ("OPTION", long): 1})
            with self.session("spread") as journal:
                service = AccountAdopter(self.plan, journal, "account")
                self.assertEqual(service.snapshot()["positions.shares.quantity"], 1)
                with self.holdings_patch(short, long, long_qty=0):
                    with self.assertRaisesRegex(JournalError, "differ"):
                        service.snapshot()

    def test_ratio_and_missing_leg(self):
        short, long = self.spread(ratio=2)
        with self.holdings_patch(short, long, short_qty=1):
            with self.session("missing") as journal:
                runner = self.start(journal)
                self.assertEqual(runner.adopter.snapshot()["account.positions.shares.quantity"], 0)
                runner.update()
                self.assertEqual(journal.owned_legs("shares"), {})
        with self.holdings_patch(short, long, short_qty=4):
            with self.session("ratio") as journal:
                self.start(journal).update()
                self.assertEqual(journal.owned_legs("shares"), {
                    ("OPTION", short): -2, ("OPTION", long): 1})

    def test_diagnostic_spread_and_conflicting_order(self):
        from io import StringIO
        from tradeplans.execution.runner import StrategyRunner
        from tradeplans.execution.state import StdoutJournal
        short, long = self.spread()
        with self.holdings_patch(short, long):
            journal = StdoutJournal(StringIO())
            service = AccountAdopter(self.plan, journal, "account",
                                     instance_id="spread", definition_hash="hash")
            runner = StrategyRunner(self.plan, journal=journal, adopter=service,
                                    observations=service.snapshot)
            runner.initialize_execution(instance_id="spread", definition_hash="hash")
            runner.update()
            self.assertEqual(service.snapshot()["positions.shares.quantity"], 1)
            with patch("tradeplans.execution.adoption.api.get_account_orders", return_value=[
                    {"status": "WORKING", "orderLegCollection": [
                        {"instrument": {"assetType": "OPTION", "symbol": short}}]}]):
                with self.assertRaisesRegex(JournalError, "Conflicting"):
                    service.snapshot()


    def test_spread_pnl_is_attributed_to_owned_units(self):
        short, long = self.spread()
        from decimal import Decimal
        from tradeplans.strategy.resolver import ContractResolver
        from tests.test_contract_resolver import contract, NAME
        source = PLAN.replace("SCHWAB:SPY", f"SCHWAB:{short}").replace(
            "  positions:", f'    quote1: {{source: "SCHWAB:{long}", timeframe: quote}}\n  positions:'
        ).replace("shares: {type: EQUITY, symbol: SPY}", f"""shares:
      type: OPTIONS
      legs:
        - {{symbol: "{short}", side: SELL}}
        - {{symbol: "{long}", side: BUY}}""").replace(
            "positions.shares.quantity}, 0", "positions.shares.pnl}, 999")
        self.plan = YamlDocumentLoader(resolver=ContractResolver({
            NAME: contract(), long: contract(name=long, strike=Decimal("5950"))
        }.get)).load(source)
        rows = [
            {"instrument": {"assetType": "OPTION", "symbol": short},
             "longQuantity": 0, "shortQuantity": 2, "averagePrice": 4, "marketValue": -600},
            {"instrument": {"assetType": "OPTION", "symbol": long},
             "longQuantity": 2, "shortQuantity": 0, "averagePrice": 2, "marketValue": 300},
        ]
        with patch("tradeplans.execution.adoption.api.get_positions", return_value=[
                {"securitiesAccount": {"positions": rows}}]):
            with self.session("pnl") as journal:
                runner = self.start(journal)
                self.assertEqual(runner.adopter.snapshot()["positions.shares.pnl"], 0)
                runner.update()
                self.assertEqual(runner.adopter.snapshot()["positions.shares.pnl"], 50)
                rows[0].pop("averagePrice")
                with self.assertRaisesRegex(JournalError, "P&L"):
                    runner.adopter.snapshot()
