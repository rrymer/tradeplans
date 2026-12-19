"""SQLite execution journal tests; no network, no account credentials."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tradeplans.execution.state import EventKind, StrategyEvent
from tradeplans.store import database
from tradeplans.store.journal import SQLiteJournal, JournalError


class JournalTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.sqlite3"
        p = patch.object(database, "legacy_db_path", return_value=self.path.with_suffix(".legacy"))
        p.start()
        self.addCleanup(p.stop)
        self.journal = self.session()

    def session(self, instance="instance", definition="hash"):
        return SQLiteJournal(instance, definition, "account", path=self.path)

    def event(self, kind, **data):
        return StrategyEvent(kind=kind, instance_id="instance", definition_hash="hash",
                             step_key="entry", action_path="0.0", invocation_id="invocation",
                             data=data)

    def payload(self, quantity=2, side="BUY"):
        return {"orderLegCollection": [{"instruction": side, "quantity": quantity,
                                        "instrument": {"assetType": "EQUITY", "symbol": "SPY"}}]}

    def reserve(self):
        return self.journal.reserve_order(self.event(EventKind.ACTION_RESERVED, action="BUY",
                                                      target="shares", order_id=None,
                                                      payload=self.payload()))

    def observe(self, quantity, status):
        leg = {**self.payload()["orderLegCollection"][0], "legId": 1}
        snapshot = {"orderId": 42, "status": "WORKING" if status == "PARTIALLY_FILLED" else status,
                    "filledQuantity": quantity, "orderLegCollection": [leg],
                    "orderActivityCollection": [{"activityType": "EXECUTION",
                        "executionLegs": [{"legId": 1, "quantity": quantity}]}] if quantity else []}
        return self.event(EventKind.ORDER_OBSERVED, order_id=42, status=status, snapshot=snapshot)

    def test_activation_lock_and_reopen(self):
        with self.journal:
            self.assertIsNone(self.journal.recover("instance"))
            self.assertEqual(self.journal.activate("entry").sequence, 1)
            with self.assertRaises(JournalError), self.session():
                pass
            with self.assertRaises(JournalError):
                self.journal.activate("entry")
        with self.session() as reopened:
            self.assertEqual(reopened.recover("instance").active_step_key, "entry")
            self.assertEqual(reopened.events()[0].sequence, 1)
        with self.session(definition="different") as reopened:
            with self.assertRaises(JournalError):
                reopened.recover("instance")

    def test_reservation_survives_restart_and_cannot_repeat(self):
        with self.journal:
            self.journal.activate("entry")
            self.assertEqual(self.reserve().sequence, 2)
            with self.assertRaises(JournalError):
                self.reserve()
        with self.session() as reopened:
            self.assertEqual(reopened.recover("instance").unresolved_invocations, ("invocation",))
            with self.assertRaises(JournalError):
                reopened.reserve_order(self.event(EventKind.ACTION_RESERVED, action="BUY",
                    target="shares", order_id=None, payload=self.payload()))

    def test_partial_fill_idempotence_and_terminal_resolution(self):
        with self.journal:
            self.journal.activate("entry")
            self.reserve()
            self.journal.append(self.event(EventKind.ORDER_LINKED, order_id=42))
            partial = self.observe(1, "PARTIALLY_FILLED")
            self.journal.append(partial)
            self.journal.append(partial)
            self.assertEqual(self.journal.owned_legs("shares"), {("EQUITY", "SPY"): 1})
            terminal = self.observe(2, "FILLED")
            self.journal.append(terminal)
            self.journal.append(replace(terminal, kind=EventKind.ACTION_RESOLVED))
            self.assertEqual(self.journal.owned_legs("shares"), {("EQUITY", "SPY"): 2})
            self.assertEqual(self.journal.recover("instance").unresolved_invocations, ())
            with self.assertRaises(JournalError):
                self.journal.append(replace(terminal, kind=EventKind.ACTION_RESOLVED))
        with self.session() as reopened:
            self.assertEqual(reopened.owned_legs("shares"), {("EQUITY", "SPY"): 2})

    def test_regressing_fill_rolls_back(self):
        with self.journal:
            self.journal.activate("entry")
            self.reserve()
            self.journal.append(self.event(EventKind.ORDER_LINKED, order_id=42))
            self.journal.append(self.observe(1, "PARTIALLY_FILLED"))
            before = self.journal.events()
            with self.assertRaises(JournalError):
                self.journal.append(self.observe(0, "WORKING"))
            self.assertEqual(self.journal.events(), before)
            self.assertEqual(self.journal.owned_legs("shares"), {("EQUITY", "SPY"): 1})

    def test_missing_fill_evidence_and_unobserved_resolution(self):
        with self.journal:
            self.journal.activate("entry")
            self.reserve()
            self.journal.append(self.event(EventKind.ORDER_LINKED, order_id=42))
            terminal = self.observe(2, "FILLED")
            with self.assertRaises(JournalError):
                self.journal.append(replace(terminal, kind=EventKind.ACTION_RESOLVED))
            data = dict(terminal.data)
            data["snapshot"] = {**data["snapshot"], "orderActivityCollection": []}
            with self.assertRaises(JournalError):
                self.journal.append(replace(terminal, data=data))
            self.assertEqual(self.journal.owned_legs("shares"), {})

    def test_close_without_owned_exposure_rejected(self):
        with self.journal:
            self.journal.activate("entry")
            with self.assertRaises(JournalError):
                self.journal.reserve_order(self.event(EventKind.ACTION_RESERVED, action="CLOSE",
                    target="shares", order_id=None, payload=self.payload(side="SELL")))
            self.assertEqual(len(self.journal.events()), 1)

    def test_suspension_is_durable(self):
        with self.journal:
            self.journal.activate("entry")
            self.journal.append(self.event(EventKind.RUN_SUSPENDED, reason="uncertain"))
        with self.session() as reopened:
            with self.assertRaises(JournalError):
                reopened.recover("instance")
            with self.assertRaises(JournalError):
                reopened.reserve_order(self.event(EventKind.ACTION_RESERVED, action="BUY",
                    target="shares", order_id=None, payload=self.payload()))

    def etf_fill(self):
        # Redacted live IBIT response; identifiers unrelated to reconciliation omitted.
        return {"orderId": 42, "status": "FILLED", "session": "NORMAL",
                "duration": "GOOD_TILL_CANCEL", "orderType": "LIMIT",
                "quantity": 1.0, "filledQuantity": 1.0, "remainingQuantity": 0.0,
                "price": 26.84, "orderStrategyType": "SINGLE",
                "orderLegCollection": [{"orderLegType": "EQUITY", "legId": 1,
                    "instrument": {"assetType": "COLLECTIVE_INVESTMENT", "symbol": "IBIT",
                                   "type": "EXCHANGE_TRADED_FUND"},
                    "instruction": "BUY", "positionEffect": "OPENING", "quantity": 1.0}],
                "orderActivityCollection": [{"activityType": "EXECUTION", "executionType": "FILL",
                    "quantity": 1.0, "orderRemainingQuantity": 0.0,
                    "executionLegs": [{"legId": 1, "quantity": 1.0, "price": 26.84}]}]}

    def reserve_etf(self, *, link=True):
        payload = {"orderLegCollection": [{"instruction": "BUY", "quantity": 1,
                                           "instrument": {"assetType": "EQUITY", "symbol": "IBIT"}}]}
        self.journal.activate("entry")
        self.journal.reserve_order(self.event(EventKind.ACTION_RESERVED, action="BUY",
                                               target="shares", order_id=None, payload=payload))
        if link:
            self.journal.append(self.event(EventKind.ORDER_LINKED, order_id=42))
        self.journal.append(self.event(EventKind.RUN_SUSPENDED, reason="Unsupported order leg"))

    def test_etf_normal_observation_preserves_raw_snapshot(self):
        with self.journal:
            self.reserve_etf()
            snapshot = self.etf_fill()
            event = self.event(EventKind.ORDER_OBSERVED, order_id=42, status="FILLED", snapshot=snapshot)
            self.journal.append(event)
            self.journal.append(replace(event, kind=EventKind.ACTION_RESOLVED))
            self.assertEqual(self.journal.owned_legs("shares"), {("EQUITY", "IBIT"): 1})
            self.assertEqual(self.journal.events()[-1].data["snapshot"], snapshot)

    def test_reconcile_suspended_etf_then_abandon(self):
        from unittest.mock import Mock
        transport = Mock(_account_hash="account")
        transport.get_order.return_value = self.etf_fill()
        with self.journal:
            self.reserve_etf()
        with self.session() as journal:
            before = journal.events()
            resolved = journal.reconcile_order(transport)
            self.assertEqual(resolved.kind, EventKind.ACTION_RESOLVED)
            self.assertEqual(journal.events()[:-2], before)
            self.assertEqual(journal.owned_legs("shares"), {("EQUITY", "IBIT"): 1})
            self.assertEqual(resolved.data["snapshot"], self.etf_fill())
            with self.assertRaisesRegex(JournalError, "No unresolved"):
                journal.reconcile_order(transport)
            with self.assertRaisesRegex(JournalError, "suspended"):
                journal.recover("instance")
            self.assertEqual(journal.abandon().data["released_legs"],
                [{"target": "shares", "asset_type": "EQUITY", "symbol": "IBIT", "quantity": 1}])
        transport.get_order.assert_called_once_with(42)
        transport.place_order.assert_not_called()
        transport.cancel_order.assert_not_called()

    def test_reconcile_rejects_invalid_or_nonterminal_evidence_without_changes(self):
        from unittest.mock import Mock
        transport = Mock(_account_hash="account")
        with self.journal:
            self.reserve_etf()
            before = self.journal.events()
            for case in ("working", "wrong_symbol", "mutual_fund", "missing_fill", "wrong_id"):
                snapshot = self.etf_fill()
                if case == "working":
                    snapshot["status"] = "WORKING"
                elif case == "wrong_symbol":
                    snapshot["orderLegCollection"][0]["instrument"]["symbol"] = "OTHER"
                elif case == "mutual_fund":
                    snapshot["orderLegCollection"][0]["instrument"]["type"] = "MUTUAL_FUND"
                elif case == "missing_fill":
                    snapshot["orderActivityCollection"] = []
                else:
                    snapshot["orderId"] = 43
                transport.get_order.return_value = snapshot
                with self.subTest(case=case), self.assertRaises(JournalError):
                    self.journal.reconcile_order(transport)
                self.assertEqual(self.journal.events(), before)
                self.assertEqual(self.journal.owned_legs("shares"), {})
            with self.assertRaisesRegex(JournalError, "unresolved"):
                self.journal.abandon()
        transport.place_order.assert_not_called()
        transport.cancel_order.assert_not_called()

    def test_reconcile_unlinked_or_wrong_account_never_reads_order(self):
        from unittest.mock import Mock
        transport = Mock(_account_hash="account")
        with self.journal:
            self.reserve_etf(link=False)
            with self.assertRaisesRegex(JournalError, "Unlinked"):
                self.journal.reconcile_order(transport)
            transport._account_hash = "other"
            with self.assertRaisesRegex(JournalError, "account differs"):
                self.journal.reconcile_order(transport)
        transport.get_order.assert_not_called()

    def test_reconcile_cli(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import Mock
        from tradeplans.cli.main import main
        transport = Mock(_account_hash="account")
        transport.get_order.return_value = self.etf_fill()
        with self.journal:
            self.reserve_etf()
        with (patch.object(database, "default_db_path", return_value=self.path),
              patch("tradeplans.conf.ensure_config_file"),
              patch("tradeplans.brokers.schwab.api.account_numbers", return_value="account"),
              patch("tradeplans.brokers.schwab.transport.SchwabHTTPTransport", return_value=transport),
              redirect_stdout(StringIO()) as out):
            self.assertEqual(main(["strategy", "reconcile", "inst"]), 0)
            self.assertIn('"order_status": "FILLED"', out.getvalue())
        transport.get_order.assert_called_once_with(42)
        transport.place_order.assert_not_called()
        transport.cancel_order.assert_not_called()

    def test_force_resume_filled_trade_atomic_advance(self):
        from unittest.mock import Mock
        from tradeplans.strategy.loader import YamlDocumentLoader
        plan = YamlDocumentLoader().load("""strategy:
  id: test
  name: test
  streams:
    quote0: {source: "SCHWAB:IBIT", timeframe: quote}
  positions:
    shares: {type: EQUITY, symbol: IBIT}
  entry: entry
  steps:
    entry:
      destination: done
      rules:
        - repeat: ONCE
          when: {op: "*"}
          actions:
            - {action: LOG, message: "entry"}
            - {action: BUY, target: shares, sizing: 1, on_failure: suspend, order: {type: LIMIT, tif: GTC, limit_price: 26.84}}
            - {action: ADVANCE}
    done:
      rules: []
""")
        path = "entry/rule[0]/action[1]"
        broker = Mock()
        broker.reconcile.return_value = ()
        transport = Mock(_account_hash="account")
        transport.get_order.return_value = self.etf_fill()
        with self.journal:
            self.journal.activate("entry")
            self.journal.append(StrategyEvent(kind=EventKind.RULE_INVOKED,
                instance_id="instance", definition_hash="hash", step_key="entry",
                data={"rule_index": 0, "repeat": "ONCE"}))
            self.journal.reserve_order(replace(self.event(EventKind.ACTION_RESERVED,
                action="BUY", target="shares", order_id=None, payload={
                    "orderLegCollection": [{"instruction": "BUY", "quantity": 1,
                    "instrument": {"assetType": "EQUITY", "symbol": "IBIT"}}]}), action_path=path))
            self.journal.append(replace(self.event(EventKind.ORDER_LINKED, order_id=42), action_path=path))
            self.journal.append(replace(self.event(EventKind.RUN_SUSPENDED, reason="read failed"), action_path=path))
            with self.assertRaisesRegex(JournalError, "unresolved"):
                self.journal.force_resume(plan, definition_hash="hash", reconciler=broker)
            self.journal.reconcile_order(transport)
            before = self.journal.events()
            with self.assertRaisesRegex(JournalError, "definition differs"):
                self.journal.force_resume(plan, definition_hash="other", reconciler=broker)
            broker.reconcile.return_value = ("holdings differ",)
            with self.assertRaisesRegex(JournalError, "holdings differ"):
                self.journal.force_resume(plan, definition_hash="hash", reconciler=broker)
            self.assertEqual(self.journal.events(), before)
            broker.reconcile.return_value = ()
            self.journal.force_resume(plan, definition_hash="hash", reconciler=broker)
            self.assertEqual([e.kind for e in self.journal.events()[-3:]],
                [EventKind.RUN_RESUMED, EventKind.STEP_ADVANCED, EventKind.RULE_COMPLETED])
            self.assertEqual(self.journal.events()[-2].action_path, "entry/rule[0]/action[2]")
            self.assertEqual(self.journal.owned_legs("shares"), {("EQUITY", "IBIT"): 1})
            with self.assertRaises(JournalError):
                self.journal.force_resume(plan, definition_hash="hash", reconciler=broker)
        with self.session() as journal:
            recovered = journal.recover("instance")
            self.assertEqual(recovered.active_step_key, "done")
            self.assertIsNone(recovered.incomplete_rule)
            self.assertEqual(recovered.unresolved_invocations, ())
        transport.place_order.assert_not_called()
        transport.cancel_order.assert_not_called()


if __name__ == "__main__":
    unittest.main()
