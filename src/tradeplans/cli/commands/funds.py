"""Read-only ETF catalog queries, separate from account funds."""
import json
import sys
from tradeplans.analytics import etfs


def run(args):
    command = args.funds_command
    if command == "industries":
        result = etfs.industries()
    elif command == "list":
        result = etfs.list(industry=args.industry,sector=args.sector,taxonomy=args.taxonomy)
    elif command == "show":
        result = etfs.get(args.symbol)
    elif command == "holdings":
        result = etfs.holdings(args.symbol,min_as_of=args.min_as_of)
    elif command == "refresh-holdings":
        def progress(row):
            print(f"{row['symbol']}: {row['status']}", file=sys.stderr, flush=True)
        result = etfs.refresh_all_holdings(provider=args.provider,
            authorized=args.authorized, offline=args.offline, refresh=args.refresh,
            min_as_of=args.min_as_of, symbols=args.symbols, delay=args.delay,
            progress=None if args.json else progress)
    else:
        result = etfs.containing(args.symbol)
    if isinstance(result, dict):
        print(json.dumps(result,indent=2))
    elif command == "containing":
        payload = {"covered_funds":result.attrs["covered_funds"],
                   "catalog_funds":result.attrs["catalog_funds"],
                   "matches":json.loads(result.to_json(orient="records"))}
        if args.json:
            print(json.dumps(payload,indent=2))
        else:
            print(f"Cached coverage: {payload['covered_funds']} / {payload['catalog_funds']} catalog funds")
            print(result.to_string(index=False))
    elif args.json:
        print(result.to_json(orient="records",indent=2))
    else:
        print(result.to_string(index=False))
    return int(command == "refresh-holdings" and result.attrs["summary"]["failed"] > 0)
