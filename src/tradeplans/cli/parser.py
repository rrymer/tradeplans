"""Argument parser for TradePlans."""
from __future__ import annotations

import argparse
from importlib.metadata import version

from tradeplans import conf


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tradeplans",
        description="Trading strategies, portfolio monitoring and broker services",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {version('tradeplans')}")
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="Initialize the selected local environment")
    init.add_argument("--catalogs", action="store_true", help="Download missing Nasdaq catalog files")
    init.add_argument("--offline", action="store_true", help="Do not contact reference providers")

    db = commands.add_parser("db", help="Manage local SQLite storage")
    db_commands = db.add_subparsers(dest="db_command", required=True)
    db_init = db_commands.add_parser("init", help="Initialize a new database")
    db_init.add_argument("--catalogs", action="store_true", help="Download missing Nasdaq catalog files")
    db_init.add_argument("--offline", action="store_true")
    db_commands.add_parser("status", help="Show path and schema version")
    db_commands.add_parser("migrate", help="Apply schema migrations")
    db_commands.add_parser("schema", help="Print current SQL schema")
    db_backup = db_commands.add_parser("backup", help="Create a consistent database snapshot")
    db_backup.add_argument("destination", nargs="?", help="Destination file or directory")
    db_backup.add_argument("--source", help="Source database path; defaults to DB_PATH")

    tail = db_commands.add_parser("tail", help="Read or follow strategy journal events as JSON lines")
    tail.add_argument("instance_id", nargs="?", help="Strategy instance identifier (omit to read all instances)")
    tail.add_argument("--source", help="SQLite database path (default: configured DB_PATH)")
    tail.add_argument("--lines", "-n", type=int, default=20, help="Number of recent events (default: 20)")
    tail.add_argument("--follow", "-f", action="store_true", help="Follow new committed events")
    tail.add_argument("--interval", type=float, default=1.0, help="Follow polling interval")

    auth = commands.add_parser("auth", help="Manage Schwab authorization")
    auth_commands = auth.add_subparsers(dest="auth_command", required=True)
    provision = auth_commands.add_parser("set", help="Store a credential using a hidden prompt")
    provision.add_argument("name", choices=("client_id", "client_secret", "gmail_app_password"))
    auth_commands.add_parser("login", help="Authorize interactively")
    auth_commands.add_parser("status", help="Show local authorization status")
    auth_commands.add_parser(
        "refresh",
        help="Force an access-token refresh using the stored refresh token",
    )

    watch = commands.add_parser("watchlist", aliases=["watchlists"], help="Manage local equity watchlists")
    watch_commands = watch.add_subparsers(dest="watchlist_command", required=True)
    for action in ("list", "show", "create", "add", "remove", "delete", "import", "export", "group"):
        sub = watch_commands.add_parser(action)
        sub.add_argument("--json", action="store_true")
        if action == "list":
            sub.add_argument("--kind", choices=["user", "system"])
        else:
            sub.add_argument("name")
        if action in ("add", "remove"):
            sub.add_argument("symbols", nargs="+")
        if action == "create":
            sub.add_argument("symbols", nargs="*")
        if action in ("import", "export"):
            sub.add_argument("file")
        if action == "show":
            for field in ("sector", "industry", "taxonomy", "source"):
                sub.add_argument("--" + field)
        if action == "group":
            sub.add_argument("--by", choices=["sector", "industry"], default="sector")
            sub.add_argument("--taxonomy", required=True)
            sub.add_argument("--source", required=True)

    funds = commands.add_parser("funds", help="Query the local ETF catalog")
    fund_commands = funds.add_subparsers(dest="funds_command", required=True)
    for name in ("industries", "list", "show", "holdings", "containing"):
        sub = fund_commands.add_parser(name)
        sub.add_argument("--json", action="store_true")
        if name in ("show", "holdings", "containing"):
            sub.add_argument("symbol")
        if name == "list":
            for field in ("industry", "sector", "taxonomy"):
                sub.add_argument("--" + field)
        if name == "holdings":
            sub.add_argument("--min-as-of", help="Earliest acceptable holdings date YYYY-MM-DD")

    bulk = fund_commands.add_parser("refresh-holdings", help="Populate cached ETF holdings")
    bulk.add_argument("--provider", choices=["spdr", "ishares"], default="spdr")
    bulk.add_argument("--authorized", action="store_true", help="Confirm permission for remote retrieval")
    bulk.add_argument("--offline", action="store_true")
    bulk.add_argument("--refresh", action="store_true", help="Redownload existing snapshots")
    bulk.add_argument("--min-as-of")
    bulk.add_argument("--symbols", nargs="+")
    bulk.add_argument("--delay", type=float, default=1.0)
    bulk.add_argument("--json", action="store_true")

    positions = commands.add_parser("positions", help="Work with account positions")
    positions_commands = positions.add_subparsers(dest="positions_command", required=True)
    positions_list_parser = positions_commands.add_parser("list", help="List positions")
    positions_list_parser.add_argument("--json", action="store_true")
    positions_list_parser.add_argument("--include-ids", action="store_true", help="Show locally assigned position UUIDs")
    positions_list_parser.add_argument("--technicals", action="store_true", help="Include 5m RSI, session volume and 10-day ADV")

    positions_funds = positions_commands.add_parser("funds", help="Display account cash and buying power")
    positions_funds.add_argument("--json", action="store_true", help="Return labeled USD balances")

    positions_add = positions_commands.add_parser(
        "add",
        help="Preview a YAML TradePlan or preview/submit a single-leg order",
    )

    positions_add.add_argument("symbol", nargs="?")
    positions_add.add_argument("instruction", nargs="?")
    positions_add.add_argument("quantity", nargs="?", type=float)
    positions_add.add_argument("--plan", metavar="PATH", help="Path to a YAML TradePlan (preview only)")

    positions_add.add_argument(
        "--asset-type",
        choices=["EQUITY", "OPTION"],
        default=conf.DEFAULT_ASSET_TYPE,
    )
    positions_add.add_argument(
        "--order-type",
        choices=["LIMIT", "MARKET"],
        default=conf.DEFAULT_ORDER_TYPE,
    )
    positions_add.add_argument("--price", type=float)
    positions_add.add_argument("--session", default=conf.DEFAULT_SESSION)
    positions_add.add_argument("--duration", default=conf.DEFAULT_DURATION)
    positions_add.add_argument(
        "--submit",
        action="store_true",
        help="Transmit a live order to Schwab",
    )
    positions_add.add_argument("--gmail-notify", action="store_true", help="Wait for execution and email confirmed fills (with --submit)")
    positions_monitor = positions_commands.add_parser(
        "monitor",
        help="Monitor Schwab positions",
    )

    positions_monitor.add_argument(
        "position_id",
        nargs="?",
        default=None,
        help="UUID of the position to monitor (omit for all positions)",
    )

    positions_monitor.add_argument(
        "--interval",
        type=float,
        default=conf.POSITION_POLL_SECONDS,
        help=f"Polling interval in seconds (default: {conf.POSITION_POLL_SECONDS:g})",
    )

    positions_monitor.add_argument("--include-ids", action="store_true", help="Show position UUIDs")
    positions_monitor.add_argument("--technicals", action="store_true", help="Include 5m RSI, session volume and 10-day ADV")
    positions_monitor.add_argument("--in-place", action="store_true", help="Clear and redraw the same terminal area on each refresh")

    positions_monitor.add_argument(
        "--once",
        action="store_true",
        help="Fetch one snapshot instead of continuous monitoring",
    )
    dashboard = commands.add_parser("dashboard", help="Monitor account positions and funds")
    dashboard.add_argument("--interval", type=float, default=conf.POSITION_POLL_SECONDS, help=f"Polling interval in seconds (default: {conf.POSITION_POLL_SECONDS:g})")
    dashboard.add_argument("--journal", metavar="PATH", help="Display simulated strategy state from a dry-run JSONL journal")
    dashboard.add_argument("--once", action="store_true", help="Display one snapshot")
    dashboard.add_argument("--include-ids", action="store_true", help="Show position UUIDs")
    dashboard.add_argument("--technicals", action="store_true", help="Include technical indicators")
    dashboard.add_argument("--in-place", action="store_true", help="Clear and redraw terminal")
    monitor_group = commands.add_parser("monitor", help="Monitoring services and alerts")
    monitor_commands = monitor_group.add_subparsers(dest="monitor_command", required=True)
    monitor_plan = monitor_commands.add_parser(
        "plan", help="Evaluate TradePlan WHEN conditions (read-only)"
    )
    monitor_plan.add_argument("--plan", required=True, metavar="PATH")
    monitor_plan.add_argument("--step", help="Named step to observe (default: entry)")
    monitor_plan.add_argument("--interval", type=float, default=conf.ALERT_POLL_SECONDS)
    monitor_plan.add_argument("--once", action="store_true", help="Evaluate a single snapshot")

    monitor_alert = monitor_commands.add_parser(
        "alert", help="Notify when a monitored metric reaches a threshold"
    )
    monitor_target = monitor_alert.add_mutually_exclusive_group(required=True)
    monitor_target.add_argument("--symbol", help="Market ticker to monitor")
    monitor_target.add_argument("--position-id", help="Active local position UUID")
    monitor_alert.add_argument("--metric", default=conf.DEFAULT_ALERT_METRIC, help="Registered metric (currently: price)")
    monitor_level = monitor_alert.add_mutually_exclusive_group(required=True)
    monitor_level.add_argument("--above", type=float, help="Notify at or above this level")
    monitor_level.add_argument("--below", type=float, help="Notify at or below this level")
    monitor_alert.add_argument("--interval", type=float, default=conf.ALERT_POLL_SECONDS, help="Poll interval in seconds")
    monitor_alert.add_argument("--stdout", action="store_true", help="Print triggered alerts to stdout")
    monitor_alert.add_argument("--notify", action="store_true", help="Request a terminal system notification")
    monitor_alert.add_argument("--gmail-notify", action="store_true", help="Email triggered alerts via Gmail")
    monitor_alert.add_argument("--once", action="store_true", help="Evaluate only one sample instead of waiting for a trigger")

    analytics = commands.add_parser("analytics", help="Price history and market indicators")
    analytics_commands = analytics.add_subparsers(dest="analytics_command", required=True)
    calculate = analytics_commands.add_parser("calculate", help="Calculate live position metrics")
    calculate.add_argument("--position-id", required=True, help="Active local position UUID")
    calculate.add_argument("--metric", choices=("pnl",), required=True, help="Position metric (pnl)")

    history = analytics_commands.add_parser("history", help="Price candles or a technical indicator")
    history.add_argument("symbol")
    history.add_argument("--metric", default=conf.DEFAULT_HISTORY_METRIC, help="price (default), rsi_N, atr_N, or vwap_session")
    history.add_argument("--period-type", choices=("day", "month", "year", "ytd"), default=conf.HISTORY_PERIOD_TYPE)
    history.add_argument("--period", type=int, default=conf.HISTORY_PERIOD)
    history.add_argument("--frequency-type", choices=("minute", "daily", "weekly", "monthly"), default=conf.HISTORY_FREQUENCY_TYPE)
    history.add_argument("--frequency", type=int, default=conf.HISTORY_FREQUENCY)
    history.add_argument("--start", help="UTC start date YYYY-MM-DD")
    history.add_argument("--end", help="UTC end date YYYY-MM-DD")
    history.add_argument("--extended-hours", action="store_true")
    history.add_argument("--limit", type=int, default=conf.HISTORY_DISPLAY_LIMIT, help="Display last N candles")
    history_output = history.add_mutually_exclusive_group()
    history_output.add_argument("--json", action="store_true", help="Print the complete API response")
    history_output.add_argument("--fields", help="Comma-separated candle fields to print as CSV")

    series = commands.add_parser("timeseries", help="Populate and query local OHLCV history")
    series_commands = series.add_subparsers(dest="timeseries_command", required=True)
    for action in ("populate", "get", "status"):
        sub = series_commands.add_parser(action)
        sub.add_argument("symbols", nargs="*")
        sub.add_argument("--watchlist")
        sub.add_argument("--frequency", default="daily",
                         choices=["daily","weekly","monthly","1m","5m","10m","15m","30m"])
        sub.add_argument("--extended-hours", action="store_true")
        sub.add_argument("--json", action="store_true")
        if action != "status":
            sub.add_argument("--start")
            sub.add_argument("--end")
        if action == "populate":
            sub.add_argument("--period")
            sub.add_argument("--incremental", action="store_true")
            sub.add_argument("--delay", type=float, default=0.25)

    options = commands.add_parser("options", help="Read option chain data")
    option_commands = options.add_subparsers(dest="options_command", required=True)
    expirations = option_commands.add_parser("expirations", help="List contract expirations")
    expirations.add_argument("symbol")
    expirations.add_argument("--include-0dte", action="store_true")
    expiration_output = expirations.add_mutually_exclusive_group()
    expiration_output.add_argument("--json", action="store_true")
    expiration_output.add_argument("--fields", help="Comma-separated expiration fields to print as CSV")
    chain = option_commands.add_parser("chain", help="Retrieve an option chain")
    chain.add_argument("symbol")
    chain.add_argument("--type", choices=("CALL", "PUT", "ALL"), default=conf.DEFAULT_CONTRACT_TYPE, dest="contract_type")
    chain.add_argument("--from-date", help="First expiration YYYY-MM-DD")
    chain.add_argument("--to-date", help="Last expiration YYYY-MM-DD")
    chain.add_argument("--strike-count", type=int, help="Number of strikes around ATM")
    chain.add_argument("--limit", type=int, default=conf.CHAIN_DISPLAY_LIMIT, help="Display up to N contracts")
    chain_output = chain.add_mutually_exclusive_group()
    chain_output.add_argument("--json", action="store_true", help="Print the complete API response")
    chain_output.add_argument("--fields", help="Comma-separated contract fields to print as CSV")

    capture = option_commands.add_parser("populate", help="Capture option chain and optionally archive observations")
    capture.add_argument("symbol")
    capture.add_argument("--cache", action="store_true")
    capture.add_argument("--type", choices=("CALL","PUT","ALL"), default="ALL", dest="contract_type")
    capture.add_argument("--from-date")
    capture.add_argument("--to-date")
    capture.add_argument("--strike-count", type=int)
    capture.add_argument("--json", action="store_true")
    for action in ("contracts","snapshots","observations"):
        sub = option_commands.add_parser(action)
        sub.add_argument("symbol")
        sub.add_argument("--json", action="store_true")
        if action == "observations":
            sub.add_argument("--snapshot-id", type=int)
            sub.add_argument("--contract-symbol")

    services = commands.add_parser("services", help="Manage Windows service slots")
    service_commands = services.add_subparsers(dest="service_command", required=True)
    service_commands.add_parser("status", help="Show capacity and assignments")
    for verb in ("provision", "deprovision", "repair"):
        operation = service_commands.add_parser(verb)
        if verb != "repair":
            operation.add_argument("--count", required=True, type=int)
        operation.add_argument("--account", help="Windows worker account (default current user)")
        if verb != "deprovision":
            operation.add_argument("--operator", help="Windows controller account (default current user)")

    mcp = commands.add_parser("mcp", help="Manage the Windows MCP server service")
    mcp_commands = mcp.add_subparsers(dest="mcp_command", required=True)
    mcp_provision = mcp_commands.add_parser("provision", help="Register the loopback MCP server")
    mcp_provision.add_argument("--account", required=True, help="Windows MCP runtime account (existing TradePlans operator)")
    mcp_provision.add_argument("--operator", help="Service management account (defaults to runtime account)")
    mcp_provision.add_argument("--port", type=int, default=8000, help="Local HTTP port")
    mcp_provision.add_argument("--allow-live", action="store_true", help="Allow explicitly authorized live strategy starts and resumes")
    mcp_provision.add_argument("--manual-start", action="store_true", help="Do not start automatically at Windows boot")
    for verb, description in (
        ("status", "Show MCP service state"), ("start", "Start the MCP server"),
        ("stop", "Stop only the MCP HTTP server"), ("restart", "Restart the MCP server"),
        ("deprovision", "Delete the stopped MCP service"),
    ):
        mcp_commands.add_parser(verb, help=description)

    strategy = commands.add_parser("strategy", help="Author and run strategy definitions")
    strategy_commands = strategy.add_subparsers(dest="strategy_command", required=True)
    install = strategy_commands.add_parser("install", help="Register an existing YAML file")
    install.add_argument("path")
    strategy_commands.add_parser("list", help="List registered strategies")
    status = strategy_commands.add_parser("status", help="Inspect installed strategies")
    status.add_argument("strategy_id", nargs="?")
    history = strategy_commands.add_parser("instances", help="Show execution history")
    history.add_argument("strategy_id", nargs="?")
    for verb in ("start", "stop", "resume", "remove", "instance"):
        operation = strategy_commands.add_parser(verb)
        operation.add_argument("strategy_id" if verb in ("start", "remove") else "instance_id")
        if verb in ("start", "resume"):
            operation.add_argument("--submit", action="store_true", required=True,
                                   help="Permit real broker orders")
    scaffold = strategy_commands.add_parser("init", help="Create a validated starter YAML definition")
    scaffold.add_argument("path", help="New .yaml or .yml file (never overwritten)")

    abandon = strategy_commands.add_parser("abandon", help="Permanently retire an instance and release local ownership without broker orders")
    abandon.add_argument("instance_id", help="Persisted instance ID or unique prefix")
    abandon.add_argument("--reason", default="Operator requested abandonment", help="Reason recorded in the journal")

    reconcile = strategy_commands.add_parser("reconcile", help="Reconcile a linked terminal broker order without resubmission or continuation")
    reconcile.add_argument("instance_id", help="Persisted instance ID or unique prefix")

    strategy_run = strategy_commands.add_parser("run", help="Observe live decisions, simulate fills, or explicitly submit orders")
    strategy_run.add_argument("path", nargs="?", help="Strategy YAML file")
    strategy_run.add_argument("--plan", dest="plan_path", help="Strategy YAML file for execution or filtering --list")
    selection = strategy_run.add_mutually_exclusive_group()
    selection.add_argument("--list", dest="list_runs", action="store_true", help="List persisted strategy instances, unfinished first")
    selection.add_argument("--resume", metavar="INSTANCE_ID", help="Resume a durable instance (requires --submit)")
    strategy_run.add_argument("--force", action="store_true", help="Explicitly resume a reconciled suspended instance (requires --resume and --submit)")
    strategy_run.add_argument("--interval", type=float, default=5.0, help="Seconds between updates (default: 5)")
    strategy_run.add_argument("--once", action="store_true", help="Perform a single update")
    strategy_run.add_argument("--dashboard", action="store_true", help="Display account dashboard alongside strategy updates")
    strategy_run.add_argument("--dashboard-interval", type=float, default=conf.POSITION_POLL_SECONDS, help="Dashboard refresh interval in seconds")
    mode = strategy_run.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Simulate immediate fills with stdout journal; no broker writes")
    mode.add_argument("--submit", action="store_true", help="Enable live execution of supported strategy actions")

    strategy_run.add_argument("--journal", metavar="PATH", help="Write dry-run events to a new JSONL file instead of stdout")
    output = strategy_run.add_mutually_exclusive_group()
    output.add_argument("--pretty", dest="pretty", action="store_true", default=None, help="Pretty-print non-live journal JSON (default for diagnostics and terminal dry runs)")
    output.add_argument("--jsonl", dest="pretty", action="store_false", help="Emit compact one-event-per-line JSON")
    data = strategy_run.add_mutually_exclusive_group()
    data.add_argument("--data", help="Inline JSON snapshot or array of snapshots (dry run only)")
    data.add_argument("--data-file", help="JSON or JSONL snapshots, optionally gzip-compressed (dry run only)")

    return parser
