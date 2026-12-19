"""Configuration consistency across CLI and direct Python call paths."""
import unittest
from unittest.mock import patch

from tradeplans.monitoring import alerts
from tradeplans import conf
from tradeplans.monitoring import positions as monitor
from tradeplans.brokers.schwab import orders
from tradeplans.brokers.schwab import market_data
from tradeplans.cli.dispatcher import build_parser


class ConfigurationTests(unittest.TestCase):
    def test_monitor_and_alert_defaults_are_shared(self):
        parser = build_parser()
        self.assertEqual(
            parser.parse_args(["positions", "monitor"]).interval,
            conf.POSITION_POLL_SECONDS,
        )
        self.assertEqual(monitor.monitor.__kwdefaults__["interval"],
                         conf.POSITION_POLL_SECONDS)
        self.assertEqual(
            parser.parse_args(["monitor", "alert", "--symbol", "SPY",
                               "--above", "10", "--stdout"]).interval,
            conf.ALERT_POLL_SECONDS,
        )
        self.assertEqual(alerts.alert.__kwdefaults__["interval"],
                         conf.ALERT_POLL_SECONDS)

    def test_history_defaults_and_limits(self):
        args = build_parser().parse_args(["analytics", "history", "SPY"])
        self.assertEqual((args.period_type, args.period, args.frequency_type,
                          args.frequency, args.limit),
                         (conf.HISTORY_PERIOD_TYPE, conf.HISTORY_PERIOD,
                          conf.HISTORY_FREQUENCY_TYPE, conf.HISTORY_FREQUENCY,
                          conf.HISTORY_DISPLAY_LIMIT))
        with patch.object(market_data, "_get", return_value={"candles": []}) as http:
            market_data.get_price_history("SPY")
        query = http.call_args.args[1]
        self.assertEqual(query["periodType"], conf.HISTORY_PERIOD_TYPE)
        self.assertEqual(query["period"], conf.HISTORY_PERIOD)
        self.assertEqual(query["frequencyType"], conf.HISTORY_FREQUENCY_TYPE)
        self.assertEqual(query["frequency"], conf.HISTORY_FREQUENCY)

    def test_order_defaults_are_shared(self):
        args = build_parser().parse_args(["positions", "add", "SPY", "BUY", "1"])
        self.assertEqual(args.order_type, conf.DEFAULT_ORDER_TYPE)
        self.assertEqual(args.session, conf.DEFAULT_SESSION)
        self.assertEqual(args.duration, conf.DEFAULT_DURATION)
        self.assertEqual(orders.SchwabOrder().session, conf.DEFAULT_SESSION)
        self.assertEqual(orders.build_single_order.__kwdefaults__["order_type"],
                         conf.DEFAULT_ORDER_TYPE)


class EnvironmentConfigurationTests(unittest.TestCase):
    def run_python(self, root, code, **overrides):
        import os
        import subprocess
        import sys
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("TRADEPLANS_")}
        home = str(root / "home")
        env.update(HOME=home, USERPROFILE=home, **overrides)
        result = subprocess.run([sys.executable, "-c", code], env=env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_isolated_environment_initialization_and_legacy_guard(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            legacy = root / "home" / ".schwab" / "positions.sqlite3"
            legacy.parent.mkdir(parents=True)
            legacy.write_bytes(b"untouched")
            production = root / "home" / ".tradeplans"
            production.mkdir()
            (production / "config.yaml").write_text("DB_PATH: /must-not-use.sqlite3\n")
            target = root / ".test"
            self.run_python(root, """
from tradeplans import conf
from tradeplans.store import database
from pathlib import Path
assert not conf.CONFIG_PATH.parent.exists()
assert conf.ensure_config_file()
assert database.initialize() == database.SCHEMA_VERSION
assert database.default_db_path() == conf.ENV_DIR / "positions.sqlite3"
assert Path(conf.DB_BACKUP_DIR) == conf.ENV_DIR / "backups"
assert database.backup().parent == conf.ENV_DIR / "backups"
""", TRADEPLANS_ENV_DIR=str(target))
            self.assertTrue((target / "config.yaml").exists())
            self.assertTrue((target / "positions.sqlite3").exists())
            self.assertEqual(legacy.read_bytes(), b"untouched")
            self.assertEqual((production / "config.yaml").read_text(),
                             "DB_PATH: /must-not-use.sqlite3\n")

    def test_override_precedence(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            cfg = root / "custom.yaml"
            cfg.write_text("DB_PATH: /yaml.sqlite3\nDB_BACKUP_DIR: /yaml-backups\n")
            self.run_python(root, """
import os
from tradeplans import conf
assert conf.CONFIG_PATH.name == "custom.yaml"
assert conf.DB_PATH == os.environ["TRADEPLANS_DB_PATH"]
assert conf.DB_BACKUP_DIR == "/yaml-backups"
assert conf.ISOLATED_ENVIRONMENT
""", TRADEPLANS_ENV_DIR=str(root / ".test"),
                 TRADEPLANS_CONFIG_PATH=str(cfg),
                 TRADEPLANS_DB_PATH=str(root / "override.sqlite3"))
            self.run_python(root, """
from tradeplans import conf
assert conf.DB_PATH == "/yaml.sqlite3"
assert conf.DB_BACKUP_DIR == "/yaml-backups"
""", TRADEPLANS_ENV_DIR=str(root / ".test"), TRADEPLANS_CONFIG_PATH=str(cfg))

    def test_default_paths_unchanged(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as temporary:
            self.run_python(Path(temporary), """
from tradeplans import conf
assert conf.ENV_DIR is None
assert conf.DB_PATH == "~/.tradeplans/positions.sqlite3"
assert conf.DB_BACKUP_DIR == "~/.tradeplans/backups"
assert not conf.ISOLATED_ENVIRONMENT
""")


if __name__ == "__main__":
    unittest.main()
