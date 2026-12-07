"""Account-bound, read-only broker observations and explicit ownership adoption."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256

from tradeplans.brokers.schwab import api
from tradeplans.brokers.schwab.instruments import instrument_key
from tradeplans.execution.state import EventKind, StrategyEvent, StdoutJournal, append_checked
from tradeplans.monitoring.strategy import schwab_snapshot
from tradeplans.store.journal import JournalError, _integer
from tradeplans.strategy.core import EquityPosition, OptionsPosition, LegSide


def position_key(position):
    """Initial adoption scope: one long option or equity, exact symbol."""
    if isinstance(position, EquityPosition):
        return ("EQUITY", position.symbol.name)
    if (isinstance(position, OptionsPosition) and len(position.legs) == 1
            and position.legs[0].side is LegSide.BUY and position.legs[0].ratio == 1):
        return ("OPTION", position.legs[0].contract.name)
    raise JournalError("Adoption mode supports equity and single long option positions only")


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
        self.keys = {alias: position_key(position) for alias, position in strategy.positions.items()}
        if not journal.durable and len(set(self.keys.values())) != len(self.keys):
            raise JournalError("Diagnostic position aliases must identify distinct instruments")

    def holdings(self):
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
            if key not in self.keys.values():
                continue
            long = _integer(row.get("longQuantity"))
            short = _integer(row.get("shortQuantity"))
            if key in holdings or (long and short):
                raise JournalError("Ambiguous account holding")
            holdings[key] = long - short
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
                if instrument_key(instrument) in self.keys.values():
                    raise JournalError("Conflicting outstanding account order")
            for child in children:
                check(child)
        for order in orders:
            check(order)

    def verify_claims(self, holdings):
        claims = (self.journal.account_owned_legs() if self.journal.durable else
                  {self.keys[alias]: qty for alias, qty in self._transient_owned.items()})
        for key, quantity in claims.items():
            if key not in self.keys.values():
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

    def snapshot(self):
        self.check_orders()
        holdings = self.holdings()
        self.verify_claims(holdings)
        owned = ({alias: self.journal.owned_legs(alias).get(key, 0)
                  for alias, key in self.keys.items()} if self.journal.durable else
                 dict(self._transient_owned))
        account = {alias: holdings.get(key, 0) for alias, key in self.keys.items()}
        return schwab_snapshot(self.strategy, simulated_positions=owned, account_positions=account)

    def adopt(self, action, step, action_path, invocation_id, *, quantity):
        key = self.keys[action.target]
        self.check_orders()
        holdings = self.holdings()
        self.verify_claims(holdings)
        event = StrategyEvent(kind=EventKind.POSITION_ADOPTED,
            instance_id=self.instance_id, definition_hash=self.definition_hash,
            step_key=step, action_path=action_path, invocation_id=invocation_id,
            data={"target": action.target, "legs": [
                {"asset_type": key[0], "symbol": key[1], "quantity": quantity}],
                "observed_quantity": holdings.get(key, 0)})
        if self.journal.durable:
            self.journal.adopt_position(event, holdings=holdings, requested={key: quantity})
        else:
            if action.target in self._transient_owned or action_path in self._transient_paths:
                raise JournalError("Target already adopted")
            if type(quantity) is not int or quantity <= 0 or holdings.get(key, 0) < quantity:
                raise JournalError("Insufficient account holdings for diagnostic adoption")
            # Local hypothetical attribution, not an exclusive account claim.
            from dataclasses import replace
            event = replace(event, data={**event.data, "diagnostic": True, "durable": False})
            append_checked(self.journal, event)
            self._transient_owned[action.target] = quantity
            self._transient_paths.add(action_path)
