"""Account-bound, read-only broker observations and explicit ownership adoption."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from math import isfinite

from tradeplans.portfolio.metrics import unrealized_pnl
from tradeplans.strategy.core import action_expressions

from tradeplans.brokers.schwab import api
from tradeplans.brokers.schwab.instruments import instrument_key
from tradeplans.execution.state import EventKind, StrategyEvent, StdoutJournal, append_checked
from tradeplans.monitoring.strategy import schwab_snapshot
from tradeplans.store.journal import JournalError, _integer
from tradeplans.strategy.core import EquityPosition, OptionsPosition, LegSide


def position_legs(position):
    """Map each exact instrument to its signed quantity per strategy unit."""
    if isinstance(position, EquityPosition):
        return {("EQUITY", position.symbol.name): 1}
    if isinstance(position, OptionsPosition):
        legs = {("OPTION", leg.contract.name):
                leg.ratio if leg.side is LegSide.BUY else -leg.ratio
                for leg in position.legs}
        if len(legs) != len(position.legs):
            raise JournalError("Duplicate option instruments in adoption position")
        return legs
    raise JournalError("Unsupported adoption position")


def position_units(legs, quantities, *, exact=False):
    """Count complete directional units; owned quantities must balance exactly."""
    if not any(quantities.values()):
        return 0
    if next(iter(legs))[0] == "EQUITY":
        return quantities.get(next(iter(legs)), 0)
    units = min(max(0, quantities.get(key, 0) // ratio)
                for key, ratio in legs.items())
    if exact and (set(quantities) - set(legs) or any(
            quantities.get(key, 0) != units * ratio for key, ratio in legs.items())):
        raise JournalError("Owned option legs are not a balanced spread")
    return units


class AccountAdopter:
    def __init__(self, strategy, journal, account_hash, *, instance_id=None, definition_hash=None):
        if journal.durable:
            if sha256(account_hash.encode()).hexdigest() != journal.account_key:
                raise JournalError("Account binding differs from journal")
            self.instance_id, self.definition_hash = journal.instance_id, journal.definition_hash
        elif isinstance(journal, StdoutJournal) and instance_id and definition_hash:
            self.instance_id, self.definition_hash = instance_id, definition_hash
        else:
            raise JournalError("Transient adoption requires a stdout journal and execution identity")
        self._transient_owned = {}
        self._transient_paths = set()
        self.strategy, self.journal, self.account_hash = strategy, journal, account_hash
        self.keys = {alias: position_legs(position) for alias, position in strategy.positions.items()}
        keys = [key for legs in self.keys.values() for key in legs]
        if len(set(keys)) != len(keys):
            raise JournalError("Position aliases must identify distinct instruments")
        self.instrument_keys = set(keys)

    def holdings(self, *, rows=None):
        accounts = api.get_positions(account_hash=self.account_hash)
        if len(accounts) != 1:
            raise JournalError("Expected one account")
        positions = accounts[0]["securitiesAccount"].get("positions", [])
        if not isinstance(positions, list):
            raise JournalError("Incomplete account holdings")
        holdings = {}
        for row in positions:
            instrument = row["instrument"]
            key = instrument_key(instrument)
            if key not in self.instrument_keys:
                continue
            long = _integer(row.get("longQuantity"))
            short = _integer(row.get("shortQuantity"))
            if key in holdings or (long and short):
                raise JournalError("Ambiguous account holding")
            holdings[key] = long - short
            if rows is not None:
                rows[key] = row
        return holdings

    def check_orders(self):
        # Schwab account order history has a one-year maximum query span.
        # A truncated or unknown response is not evidence of absence.
        end = datetime.now(timezone.utc)
        start = end - timedelta(days=364)
        orders = api.get_account_orders(self.account_hash,
            start=start.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            end=end.isoformat(timespec="milliseconds").replace("+00:00", "Z"))
        def check(order):
            if order.get("status") in {"FILLED", "CANCELED", "EXPIRED", "REJECTED", "REPLACED"}:
                # Child orders may remain active after their parent fills.
                for child in order.get("childOrderStrategies", []):
                    check(child)
                return
            legs = order.get("orderLegCollection", [])
            children = order.get("childOrderStrategies", [])
            if not legs and not children:
                raise JournalError("Unknown outstanding order structure")
            for leg in legs:
                instrument = leg["instrument"]
                if instrument_key(instrument) in self.instrument_keys:
                    raise JournalError("Conflicting outstanding account order")
            for child in children:
                check(child)
        for order in orders:
            check(order)

    def verify_claims(self, holdings):
        claims = (self.journal.account_owned_legs() if self.journal.durable else
                  {key: qty * ratio for alias, qty in self._transient_owned.items()
                   for key, ratio in self.keys[alias].items()})
        for key, quantity in claims.items():
            if key not in self.instrument_keys:
                continue
            actual = holdings.get(key, 0)
            if actual * quantity <= 0 or abs(actual) < abs(quantity):
                raise JournalError("Account holdings differ from attributed ownership")

    def reconcile(self, recovered):
        try:
            if recovered.unresolved_invocations:
                raise JournalError("Adoption mode cannot resume broker orders")
            self.check_orders()
            self.verify_claims(self.holdings())
        except JournalError as exc:
            return (str(exc),)
        return ()

    def owned_quantities(self):
        if not self.journal.durable:
            return dict(self._transient_owned)
        return {alias: position_units(legs, self.journal.owned_legs(alias), exact=True)
                for alias, legs in self.keys.items()}

    def snapshot(self):
        self.check_orders()
        rows = {}
        holdings = self.holdings(rows=rows)
        self.verify_claims(holdings)
        owned = self.owned_quantities()
        account = {alias: position_units(legs, {key: holdings.get(key, 0) for key in legs})
                   for alias, legs in self.keys.items()}
        refs = {ref for step in self.strategy.steps.values() for rule in step.rules
                for expr in (rule.condition, *(expr for action in rule.actions
                                               for expr in action_expressions(action)))
                for ref in expr.references()}
        pnl = {}
        for alias, legs in self.keys.items():
            if f"positions.{alias}.pnl" not in refs:
                continue
            units = owned.get(alias, 0)
            total = 0.0
            if units:
                for key, ratio in legs.items():
                    actual = holdings.get(key, 0)
                    quantity = units * ratio
                    if actual * quantity <= 0 or abs(quantity) > abs(actual):
                        raise JournalError(f"Cannot attribute P&L for {alias}: {key[1]}")
                    row = rows[key]
                    # Prefer resolved contract multiplier to the standard-option fallback.
                    position = self.strategy.positions[alias]
                    if isinstance(position, OptionsPosition):
                        contract = next(leg.contract for leg in position.legs
                                        if leg.contract.name == key[1])
                        row = {**row, "instrument": {**row["instrument"],
                               "multiplier": float(contract.multiplier)}}
                    value = unrealized_pnl(row)
                    if value is None or not isfinite(value):
                        raise JournalError(f"Missing valid P&L inputs for {alias}: {key[1]}")
                    total += value * (quantity / actual)
            if not isfinite(total):
                raise JournalError(f"Invalid aggregate P&L for {alias}")
            pnl[alias] = total
        return schwab_snapshot(self.strategy, simulated_positions=owned,
                               account_positions=account, position_pnl=pnl)

    def adopt(self, action, step, action_path, invocation_id, *, quantity):
        legs = self.keys[action.target]
        if type(quantity) is not int or quantity <= 0:
            raise JournalError("Invalid adoption quantity")
        requested = {key: quantity * ratio for key, ratio in legs.items()}
        if self.journal.durable:
            with self.journal.account_guard(requested):
                return self._claim(action, step, action_path, invocation_id, quantity, legs, requested)
        return self._claim(action, step, action_path, invocation_id, quantity, legs, requested)

    def _claim(self, action, step, action_path, invocation_id, quantity, legs, requested):
        self.check_orders()
        holdings = self.holdings()
        self.verify_claims(holdings)
        event = StrategyEvent(kind=EventKind.POSITION_ADOPTED,
            instance_id=self.instance_id, definition_hash=self.definition_hash,
            step_key=step, action_path=action_path, invocation_id=invocation_id,
            data={"target": action.target, "legs": [
                {"asset_type": key[0], "symbol": key[1], "quantity": qty}
                for key, qty in sorted(requested.items())],
                "observed_quantity": position_units(legs, {key: holdings.get(key, 0) for key in legs})})
        if self.journal.durable:
            self.journal.adopt_position(event, holdings=holdings, requested=requested)
        else:
            if action.target in self._transient_owned or action_path in self._transient_paths:
                raise JournalError("Target already adopted")
            if any(holdings.get(key, 0) * qty <= 0 or abs(holdings.get(key, 0)) < abs(qty)
                   for key, qty in requested.items()):
                raise JournalError("Insufficient account holdings for diagnostic adoption")
            # Local hypothetical attribution, not an exclusive account claim.
            from dataclasses import replace
            event = replace(event, data={**event.data, "diagnostic": True, "durable": False})
            append_checked(self.journal, event)
            self._transient_owned[action.target] = quantity
            self._transient_paths.add(action_path)
