"""Headless local candle population and query commands."""
import sys
from tradeplans.analytics import timeseries


def run(args):
    kwargs = dict(symbols=args.symbols or None,watchlist=args.watchlist,
                  frequency=args.frequency,extended_hours=args.extended_hours)
    command = args.timeseries_command
    if command == "populate":
        def progress(row):
            print(f"{row['symbol']}: {row['status']} ({row['received']} candles)",
                  file=sys.stderr,flush=True)
        frame = timeseries.populate(**kwargs,period=args.period,start=args.start,end=args.end,
            incremental=args.incremental,delay=args.delay,progress=None if args.json else progress)
    elif command == "get":
        frame = timeseries.get(**kwargs,start=args.start,end=args.end)
    else:
        frame = timeseries.status(**kwargs)
    print(frame.to_json(orient="records",date_format="iso",indent=2) if args.json else frame.to_string(index=False))
    return int(command == "populate" and frame.status.eq("failed").any())
