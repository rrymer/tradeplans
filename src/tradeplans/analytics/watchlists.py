"""Pandas interface for local named equity watchlists. No broker access."""
import csv
from pathlib import Path
import pandas as pd
from tradeplans.store.watchlists import WatchlistStore, WatchlistError


def _records(symbols):
    if isinstance(symbols, str):
        symbols = [symbols]
    if isinstance(symbols, pd.DataFrame):
        symbols = symbols.to_dict("records")
    return [{"symbol": item} if isinstance(item, str) else
            {key: None if pd.isna(value) else value for key, value in item.items()
             if key in {"symbol", "name", "exchange", "weight", "asset_type"}}
            for item in symbols]


def create(name, *, symbols=(), path=None):
    with WatchlistStore(path) as store:
        store.add_many(name, _records(symbols), create=True)
    return get(name, path=path)


def add(name, symbols, *, path=None):
    with WatchlistStore(path) as store:
        return store.add_many(name, _records(symbols))


def remove(name, symbols, *, path=None):
    if isinstance(symbols, str):
        symbols = [symbols]
    with WatchlistStore(path) as store:
        return store.remove_many(name, symbols)


def delete(name, *, path=None):
    with WatchlistStore(path) as store:
        store.delete(name)


def list(*, kind=None, path=None):
    if kind not in (None, "user", "system"):
        raise WatchlistError("kind must be user or system")
    with WatchlistStore(path) as store:
        frame = pd.read_sql_query(
            "SELECT w.*,COUNT(m.instrument_id) AS member_count FROM watchlists w "
            "LEFT JOIN watchlist_members m ON m.watchlist_id=w.id "
            "GROUP BY w.id ORDER BY w.name COLLATE NOCASE", store.db)
    return frame if kind is None else frame.loc[frame.kind.eq(kind)].reset_index(drop=True)


def get(name, *, sector=None, industry=None, taxonomy=None, source=None, path=None):
    """Return one row per membership/classification; unclassified members remain.

    Select taxonomy and source to avoid double-counting across classifications.
    """
    with WatchlistStore(path) as store:
        row = store._watchlist(name)
        join = " LEFT JOIN instrument_classifications c ON c.instrument_id=i.id"
        params = []
        for field, value in (("taxonomy", taxonomy), ("source", source)):
            if value is not None:
                join += f" AND c.{field}=? COLLATE NOCASE"
                params.append(value)
        sql = ("SELECT i.symbol,i.asset_type,i.exchange,i.name,m.weight,"
               "m.created_at AS member_created_at,c.taxonomy,c.source,c.sector,c.industry,c.as_of "
               "FROM watchlist_members m JOIN instruments i ON i.id=m.instrument_id" + join +
               " WHERE m.watchlist_id=?")
        params.append(row["id"])
        for field, value in (("sector", sector), ("industry", industry)):
            if value is not None:
                sql += f" AND c.{field}=? COLLATE NOCASE"
                params.append(value)
        frame = pd.read_sql_query(sql + " ORDER BY i.symbol,i.asset_type,c.taxonomy,c.source",
                                  store.db, params=params)
        frame.attrs["watchlist"] = dict(row)
        return frame


def group(name, *, by="sector", taxonomy, source, path=None):
    """Count members and sum known weights within one explicit classification."""
    if by not in {"sector", "industry"}:
        raise WatchlistError("by must be sector or industry")
    if not taxonomy or not source:
        raise WatchlistError("taxonomy and source are required")
    frame = get(name, taxonomy=taxonomy, source=source, path=path)
    grouped = frame.groupby(by, dropna=False)
    return grouped.agg(member_count=("symbol", "size"),
                       weight=("weight", lambda values: values.sum(min_count=1))).reset_index()


def import_csv(name, file, *, path=None):
    """Merge CSV into a user list atomically; never replace existing weights."""
    with Path(file).expanduser().open(newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        fields = reader.fieldnames or []
        if "symbol" not in fields or len(set(fields)) != len(fields):
            raise WatchlistError("CSV requires a unique symbol column")
        records = []
        for row in reader:
            if None in row or any(value is None for value in row.values()):
                raise WatchlistError("Incomplete CSV record")
            record = {key: row[key].strip() for key in ("symbol", "asset_type", "exchange", "name", "weight") if key in row}
            record["asset_type"] = record.get("asset_type") or "EQUITY"
            for key in ("exchange", "name"):
                record[key] = record.get(key) or None
            weight = record.get("weight")
            record["weight"] = float(weight) if weight else None
            records.append(record)
    with WatchlistStore(path) as store:
        return store.add_many(name, records, create=True)


def export_csv(name, file, *, path=None):
    """Export membership only, without duplicate rows from classifications."""
    with WatchlistStore(path) as store:
        frame = pd.DataFrame(store.members(name), columns=["symbol", "asset_type", "exchange", "name", "weight"])
    # Exclusive creation protects unrelated files.
    with Path(file).expanduser().open("x", newline="", encoding="utf-8") as stream:
        frame.to_csv(stream, index=False)
    return len(frame)
