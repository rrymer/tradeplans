"""Read-only account dashboard for Schwab positions."""
from __future__ import annotations

from datetime import datetime, timezone
import sys
import time

from tradeplans import conf
from tradeplans.brokers.schwab.api import SchwabAPIError, get_positions
from tradeplans.analytics.technicals import technicals_for_positions
from tradeplans.portfolio.funds import account_funds
from tradeplans.portfolio.option_structures import option_codes
from tradeplans.portfolio.positions import dashboard_rows, render_positions
from tradeplans.brokers.schwab.quotes import prices_for_positions
from tradeplans.store.positions import PositionStore


def _account():
    accounts = get_positions()
    if len(accounts) != 1:
        raise ValueError("Expected exactly one Schwab account")
    return accounts[0]


def _balances(account):
    return {"fetched_at": datetime.now(timezone.utc).isoformat(), "funds": account_funds(account)}


def funds_snapshot():
    """Read available balances without fetching quotes or technical history."""
    return _balances(_account())


def dashboard_snapshot(*, symbol=None, technicals=False):
    """Fetch one broker snapshot without reconciling local position or order IDs."""
    account = _account()
    snapshot = _balances(account)
    positions = account["securitiesAccount"].get("positions")
    if positions is None:
        positions = []
    if not isinstance(positions, list):
        raise ValueError("Expected a list of positions")
    # Infer structures on the full account before narrowing the quote requests.
    codes = option_codes(positions)
    selected = positions if symbol is None else [
        pos for pos in positions
        if pos["instrument"]["symbol"].strip().upper() == symbol.strip().upper()
    ]
    try:
        prices = prices_for_positions(selected)
    except SchwabAPIError:
        prices = {}
        snapshot["warning"] = "Quote request failed. Showing account values without quotes."
    metrics = technicals_for_positions(selected) if technicals else None
    snapshot["positions"] = dashboard_rows(selected, prices, codes=codes, technicals=metrics)
    return snapshot


def position_task(
    *, position_id: str | None = None, interval: float = conf.POSITION_POLL_SECONDS,
    once: bool = False, include_ids: bool = False, in_place: bool = False,
    show_technicals: bool = False,
):
    """Construct a finite dashboard update without fetching a snapshot."""
    from tradeplans.cli.tasks import Task

    def update() -> bool:
        accounts = [_account()]
        positions = accounts[0]["securitiesAccount"].get("positions") or []
        with PositionStore() as store:
            ids = store.reconcile(positions)
            unknown = None
            if position_id and position_id not in ids.values():
                pending = store.pending(position_id)
                if pending:
                    unknown = (f'{position_id}: order tracking ID, state={pending["state"]}; '
                               "no confirmed active position with this UUID")
                else:
                    unknown = (f"{position_id}: no active position found "
                               "(closed, unknown, or not yet visible)")
        selected = [
            pos for pos in positions
            if not position_id or ids[PositionStore.key(pos.get("instrument") or {})] == position_id
        ]
        quotes = prices_for_positions(selected)
        metrics = technicals_for_positions(selected) if show_technicals and not unknown else None
        display = (unknown or render_positions(
            accounts, ids, quotes, position_id=position_id, include_ids=include_ids,
            technicals=metrics,
        ))
        # Explicit opt-in: never guess terminal capabilities from isatty().
        # Keep --once useful for scripts and deterministic tests.
        # Clear first, then explicitly home the cursor. Emit the entire frame
        # together so terminal adapters do not receive a separate clear write.
        prefix = "\x1b[2J\x1b[H" if in_place and not once else ""
        sys.stdout.write(prefix + display + "\n")
        sys.stdout.flush()
        return once

    return Task(update, interval)


def monitor(
    *, position_id: str | None = None, interval: float = conf.POSITION_POLL_SECONDS,
    once: bool = False, include_ids: bool = False, in_place: bool = False,
    show_technicals: bool = False,
) -> None:
    task = position_task(position_id=position_id, interval=interval, once=once,
                         include_ids=include_ids, in_place=in_place,
                         show_technicals=show_technicals)
    try:
        while not task.update():
            time.sleep(task.interval)
    except KeyboardInterrupt:
        print("\nMonitoring stopped.")
