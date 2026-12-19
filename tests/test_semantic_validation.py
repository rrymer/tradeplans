"""Broker-free regression cases for static plan validation."""
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tradeplans.cli.main import main
from tradeplans.strategy.loader import YamlDocumentLoader
from tradeplans.strategy.resolver import ContractResolver
from tradeplans.strategy.semantics import TradePlanSemanticError
from tests.test_contract_resolver import NAME, contract
from tests.test_leg_parameters import OTHER, PLAN as SPREAD
from tests.test_tradeplan_loader import VALID


class SemanticTests(TestCase):
    def setUp(self):
        self.load = YamlDocumentLoader(resolver=ContractResolver(lambda _: contract())).load

    def test_inactive_rule_and_bare_parameter_path(self):
        path = "positions.short_xyz.parameters.threshold"
        source = VALID.replace("symbol: XYZ", "symbol: XYZ, parameters: {threshold: 80}")
        with self.assertRaisesRegex(TradePlanSemanticError, r"manage.rule.*profit.*args\[1\].*number.*string.*\{ref:"):
            self.load(source.replace(", 80]", f", {path}]"))
        self.load(source.replace(", 80]", f", {{ref: {path}}}]"))
        with self.assertRaisesRegex(TradePlanSemanticError, "manage.rule.*missing"):
            self.load(source.replace(", 80]", ", {ref: positions.short_xyz.parameters.missing}]"))

    def test_named_leg_reference_hint(self):
        path = "positions.spread.legs.long_put.parameters.threshold"
        metadata = {NAME: contract(), OTHER: contract(name=OTHER, strike=Decimal("5950"))}
        loader = YamlDocumentLoader(resolver=ContractResolver(metadata.get))
        with self.assertRaisesRegex(TradePlanSemanticError, "did you mean.*long_put"):
            loader.load(SPREAD.replace("{ref: " + path + "}", path))

    def test_operand_and_action_types(self):
        for value in ("{ref: xyz.ask}", "{op: AND, args: [true, 1]}",
                      "{op: '<', args: [true, false]}", "{op: NOT, args: [1, 2]}"):
            with self.subTest(value=value), self.assertRaises(TradePlanSemanticError):
                self.load(VALID.replace("{ref: positions.short_xyz.is_flat}", value))
        with self.assertRaisesRegex(TradePlanSemanticError, "actions.*sizing.*boolean"):
            self.load(VALID.replace("sizing: 100", "sizing: {ref: account.positions.short_xyz.is_flat}"))
        self.load(VALID.replace("{ref: positions.short_xyz.is_flat}", "{op: '=', args: [abc, def]}")
                  .replace("sizing: 100", "sizing: {op: '+', args: [1, 2]}"))

    def test_equity_coverage_and_shared_stream(self):
        self.load(VALID.replace("  positions:", "  positions:\n    other: {type: EQUITY, symbol: XYZ}"))
        for source in ("SCHWAB:QQQ", "SCHWAB:XYZ"):
            plan = VALID.replace("SCHWAB:XYZ", source)
            if source.endswith("XYZ"):
                plan = plan.replace("timeframe: quote", "timeframe: 1h")
            with self.assertRaisesRegex(TradePlanSemanticError, "short_xyz.*missing quote"):
                self.load(plan)

    def test_wrong_option_expiry_even_with_correct_stream_present(self):
        wrong = NAME.replace("261218", "261231")
        source = VALID.replace("  streams:", f"""  streams:
    premium: {{source: 'SCHWAB:{wrong}', timeframe: quote}}
    exact: {{source: 'SCHWAB:{NAME}', timeframe: quote}}""").replace(
            "type: EQUITY, symbol: XYZ", f"type: OPTIONS, legs: [{{side: BUY, symbol: '{NAME}'}}]")
        for kind in ("LIMIT", "STOP"):
            field = kind.lower() + "_price"
            plan = source.replace("type: MARKET, tif: DAY",
                                  f"type: {kind}, tif: GTC, {field}: {{ref: premium.ask}}", 1)
            with self.assertRaisesRegex(TradePlanSemanticError, f"{field}.*short_xyz.*261218.*premium.*261231"):
                self.load(plan)
            self.load(plan.replace("premium.ask", "exact.ask"))

    def test_rejected_before_startup(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "invalid.yaml"
            for invalid in (VALID.replace(", 80]", ", wrong]"), VALID.replace("SCHWAB:XYZ", "SCHWAB:QQQ")):
                path.write_text(invalid, encoding="utf8")
                for mode in ([], ["--dry-run"], ["--submit"]):
                    with (self.subTest(mode=mode), patch("tradeplans.conf.ensure_config_file"),
                          patch("tradeplans.execution.live.account_numbers") as account,
                          patch("tradeplans.execution.live.SQLiteJournal") as journal,
                          patch("tradeplans.brokers.schwab.transport.SchwabHTTPTransport") as transport,
                          redirect_stdout(StringIO()), redirect_stderr(StringIO()) as err):
                        self.assertNotEqual(main(["strategy", "run", str(path), *mode]), 0)
                        self.assertRegex(err.getvalue(), "expected number|missing quote")
                        account.assert_not_called()
                        journal.assert_not_called()
                        transport.assert_not_called()
