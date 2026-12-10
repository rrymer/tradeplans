"""options command handlers."""
from __future__ import annotations

import argparse
from tradeplans import conf
from tradeplans.cli.errors import CommandError


def run(args: argparse.Namespace) -> int:
    if args.command == "options" and args.options_command == "expirations":
        import json
        from tradeplans.brokers.schwab.market_data import get_option_expirations
        from tradeplans.cli.formatting import parse_fields, print_fields

        fields = parse_fields(args.fields) if args.fields is not None else None
        expirations = get_option_expirations(args.symbol)
        if not args.include_0dte:
            expirations = [x for x in expirations
                           if isinstance(x, dict) and x.get("daysToExpiration", -1) > 0]
        if args.json:
            print(json.dumps(expirations, indent=2))
        elif fields is not None:
            print_fields(expirations, fields)
        else:
            for x in expirations:
                print(f"{x.get('expirationDate')}  "
                      f"DTE:{x.get('daysToExpiration')}  "
                      f"Type:{x.get('expirationType', '-')}")
        return 0

    if args.command == "options" and args.options_command == "chain":
        import json
        from itertools import islice
        from tradeplans.brokers.schwab.market_data import get_option_chain, iter_option_contracts
        from tradeplans.cli.formatting import parse_fields, print_fields

        if args.limit < 0:
            raise CommandError("--limit must be nonnegative")
        fields = parse_fields(args.fields) if args.fields is not None else None
        chain = get_option_chain(
            args.symbol, contract_type=args.contract_type,
            from_date=args.from_date, to_date=args.to_date,
            strike_count=args.strike_count,
        )
        if args.json:
            print(json.dumps(chain, indent=2))
        elif fields is not None:
            contracts = islice(iter_option_contracts(chain), args.limit)
            rows = (
                {**contract, "side": side, "expirationKey": expiration,
                 "strikeKey": strike}
                for side, expiration, strike, contract in contracts
            )
            print_fields(rows, fields)
        else:
            print(f"{chain.get('symbol', args.symbol)}  "
                  f"Underlying:{chain.get('underlyingPrice', '-')}  "
                  f"Delayed:{chain.get('isDelayed', '-')}")
            for side, expiration, strike, contract in islice(iter_option_contracts(chain), args.limit):
                print(f"{side:4} {expiration:17} {strike:>8}  "
                      f"Bid:{contract.get('bidPrice', '-')}  "
                      f"Ask:{contract.get('askPrice', '-')}  "
                      f"OI:{contract.get('openInterest', '-')}")
        return 0
    if args.options_command in ("populate","contracts","snapshots","observations"):
        from tradeplans.analytics import options
        action = args.options_command
        if action == "populate":
            frame = options.populate(args.symbol,cache=args.cache,contract_type=args.contract_type,
                                     from_date=args.from_date,to_date=args.to_date,strike_count=args.strike_count)
            if not args.json:
                print(f"Snapshot {frame.attrs['snapshot_id']}: {len(frame)} contracts; cached={args.cache}")
                return 0
        elif action == "observations":
            frame = options.observations(args.symbol,snapshot_id=args.snapshot_id,symbol=args.contract_symbol)
        else:
            frame = getattr(options,action)(args.symbol)
        print(frame.to_json(orient="records",indent=2) if args.json else frame.to_string(index=False))
        return 0
    raise CommandError("Unknown command")
