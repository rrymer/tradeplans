"""Position display, shared by single-snapshot and continuously refreshed commands."""
from __future__ import annotations

import json
from typing import Any

from tradeplans.brokers.schwab.api import get_positions
from tradeplans.analytics.technicals import technicals_for_positions
from tradeplans.portfolio.funds import render_funds
from tradeplans.portfolio.metrics import finite_number, unrealized_pnl
from tradeplans.portfolio.option_structures import option_codes
from tradeplans.brokers.schwab.quotes import prices_for_positions
from tradeplans.store.positions import PositionStore


def _fmt(value: Any, digits: int = 2) -> str:
    if value is None:
        return "-"
    try:
        return f"{float(value):,.{digits}f}"
    except (ValueError, TypeError):
        return str(value)


def _asset_code(asset_type: str) -> str:
    kind = asset_type.upper()
    if kind in {"EQUITY", "COLLECTIVE_INVESTMENT", "COLLECTIVE INVESTMENT"}:
        return "E"
    if kind == "OPTION":
        return "O"
    return "?"


def _volume(value: float | None) -> str:
    if value is None:
        return "-"
    if abs(value) >= 1_000_000:
        return f"{value / 1_000_000:.1f}m"
    if abs(value) >= 1000:
        return f"{value / 1000:.1f}k"
    return f"{value:.0f}"


def dashboard_rows(positions, prices, *, codes, technicals=None):
    """Project only display fields. Keep broker account metadata out of the result."""
    rows = []
    for position in positions:
        instrument = position.get("instrument") or {}
        key = PositionStore.key(instrument)
        asset = instrument["assetType"].strip().upper()
        price, underlying = prices.get(key, (None, None))
        row = {
            "symbol": instrument["symbol"],
            "asset_type": asset,
            "code": codes.get(key, _asset_code(asset)),
            "long_quantity": finite_number(position.get("longQuantity")),
            "short_quantity": finite_number(position.get("shortQuantity")),
            "average_price": finite_number(position.get("averagePrice")),
            "price": finite_number(price),
            "underlying_price": finite_number(underlying),
            "market_value": finite_number(position.get("marketValue")),
            "day_pnl": finite_number(position.get("currentDayProfitLoss")),
            "unrealized_pnl": finite_number(unrealized_pnl(position)),
        }
        if technicals is not None:
            values = technicals.get(key) or {}
            row["technicals"] = {name: finite_number(values.get(name))
                                 for name in ("rsi_5m", "session_volume", "adv_10d")}
        rows.append(row)
    return rows


def render_positions(
    accounts: list[dict[str, Any]],
    identities: dict[str, str],
    prices: dict[str, tuple[float | None, float | None]],
    *,
    include_ids: bool = False,
    position_id: str | None = None,
    technicals: dict[str, dict[str, float | None]] | None = None,
) -> str:
    """Render one snapshot without I/O, network access, or persistence."""
    lines = []
    for i, item in enumerate(accounts, 1):
        sec = item["securitiesAccount"]
        positions = sec.get("positions") or []
        if position_id:
            positions = [
                p for p in positions
                if identities[PositionStore.key(p.get("instrument") or {})] == position_id
            ]
        number = str(sec.get("accountNumber", ""))
        label = f"...{number[-4:]}" if number else f"#{i}"
        lines.append(f"Account {label}: {len(positions)} position(s)")
        lines.append(render_funds(item))
        if not positions:
            continue
        codes = option_codes(sec.get("positions") or [])
        headings = ["Symbol", "A", "Long", "Short", "Avg trade", "Price", "Underlying", "Market value", "P/L"]
        if technicals is not None:
            headings.extend(["RSI 5m", "Vol sess", "ADV 10d"])
        if include_ids:
            headings.insert(0, "UUID")
        rows = []
        data = dashboard_rows(positions, prices, codes=codes, technicals=technicals)
        for pos, item_row in zip(positions, data):
            row = [item_row["symbol"], item_row["code"]]
            row.extend(_fmt(item_row[name]) for name in (
                "long_quantity", "short_quantity", "average_price", "price",
                "underlying_price", "market_value", "day_pnl"))
            if technicals is not None:
                values = item_row["technicals"]
                row.extend([
                    _fmt(values.get("rsi_5m"), 1),
                    _volume(values.get("session_volume")),
                    _volume(values.get("adv_10d")),
                ])
            if include_ids:
                row.insert(0, identities[PositionStore.key(pos["instrument"])])
            rows.append(row)
        widths = [max(len(h), *(len(str(row[j])) for row in rows)) for j, h in enumerate(headings)]
        lines.append("  ".join(h.ljust(widths[j]) for j, h in enumerate(headings)))
        lines.append("  ".join("-" * width for width in widths))
        lines.extend("  ".join(str(value).ljust(widths[j]) for j, value in enumerate(row)) for row in rows)
    return "\n".join(lines)


def list_positions(
    *, account: str | None = None, as_json: bool = False, include_ids: bool = False,
    show_technicals: bool = False,
) -> None:
    accounts = get_positions()
    if len(accounts) != 1:
        raise ValueError("Expected exactly one account snapshot")
    positions = accounts[0]["securitiesAccount"].get("positions") or []
    with PositionStore() as store:
        identities = store.reconcile(positions)
    prices = prices_for_positions(positions)
    technicals = technicals_for_positions(positions) if show_technicals else None
    if as_json:
        # Do not mutate Schwab's response; include calculated prices in distinct fields.
        payload = json.loads(json.dumps(accounts))
        for pos in payload[0]["securitiesAccount"].get("positions") or []:
            key = PositionStore.key(pos.get("instrument") or {})
            instrument_price, underlying_price = prices.get(key, (None, None))
            pos["currentPrice"] = instrument_price
            if (pos.get("instrument") or {}).get("assetType", "").upper() == "OPTION":
                pos["underlyingPrice"] = underlying_price
            if show_technicals:
                pos["technicals"] = (technicals or {}).get(key, {})
            if include_ids:
                pos["localPositionId"] = identities[key]
        print(json.dumps(payload, indent=2))
        return
    print(render_positions(accounts, identities, prices, include_ids=include_ids,
                           technicals=technicals))
