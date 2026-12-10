"""Local watchlist CLI."""
import json
import pandas as pd
from tradeplans.analytics import watchlists


def run(args):
    action = args.watchlist_command
    if action == "list":
        result = watchlists.list(kind=args.kind)
    elif action == "show":
        result = watchlists.get(args.name, sector=args.sector, industry=args.industry,
                                taxonomy=args.taxonomy, source=args.source)
    elif action == "create":
        result = watchlists.create(args.name, symbols=args.symbols)
    elif action == "add":
        result = {"added": watchlists.add(args.name, args.symbols)}
    elif action == "remove":
        result = {"removed": watchlists.remove(args.name, args.symbols)}
    elif action == "delete":
        watchlists.delete(args.name)
        result = {"deleted": args.name}
    elif action == "import":
        result = {"added": watchlists.import_csv(args.name, args.file)}
    elif action == "export":
        result = {"exported": watchlists.export_csv(args.name, args.file)}
    elif action == "group":
        result = watchlists.group(args.name, by=args.by, taxonomy=args.taxonomy, source=args.source)
    else:
        raise ValueError("Unknown watchlist command")
    if isinstance(result, pd.DataFrame):
        print(result.to_json(orient="records", indent=2) if args.json else result.to_string(index=False))
    else:
        print(json.dumps(result))
    return 0
