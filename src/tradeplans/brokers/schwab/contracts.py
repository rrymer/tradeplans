"""Resolve standard option metadata from an exact Schwab chain contract."""
from datetime import datetime
from decimal import Decimal

from tradeplans.brokers.schwab.market_data import get_option_chain, iter_option_contracts
from tradeplans.strategy.contracts import Equity, Option
from tradeplans.strategy.resolver import ContractResolutionError, decompose_option_symbol


def resolve_option(symbol):
    root, right, strike, expiry = decompose_option_symbol(symbol)
    chain = get_option_chain(root, contract_type=right.value,
                             from_date=expiry, to_date=expiry)
    matches = [contract for _, _, _, contract in iter_option_contracts(chain)
               if contract.get("symbol") == symbol]
    if len(matches) != 1:
        raise ContractResolutionError("Exact option contract not found")
    item = matches[0]
    # Restrict adoption to standard physically settled equity options.
    # Do not infer missing metadata from the OCC identifier.
    if (item.get("nonStandard") is not False or item.get("mini") is not False
            or item.get("settlementType") not in {"P", "PHYSICAL"}
            or item.get("exerciseType") not in {"A", "AMERICAN"}
            or item.get("multiplier") != 100):
        raise ContractResolutionError("Unsupported or incomplete standard equity option terms")
    expiration = datetime.fromisoformat(item["expirationDate"].replace("Z", "+00:00"))
    if expiration.date() != expiry or expiration.tzinfo is None:
        raise ContractResolutionError("Invalid option expiration metadata")
    if Decimal(str(item["strikePrice"])) != strike:
        raise ContractResolutionError("Option strike metadata differs")
    if item.get("putCall") != right.value:
        raise ContractResolutionError("Option right metadata differs")
    return Option(name=symbol, underlying=Equity(root), expiration=expiration,
                  strike=strike,
                  right=right,
                  multiplier=Decimal(100), settlement_type=Option.Settlement.PHYSICAL,
                  exercise_type=Option.Exercise.AMERICAN)
