"""Local security master and watchlist persistence, with no broker access."""
from __future__ import annotations

from datetime import date
import math

from tradeplans.store.database import connect


class WatchlistError(ValueError):
    """Invalid or disallowed watchlist operation."""


def _required(value, label):
    if not isinstance(value, str) or not value.strip():
        raise WatchlistError(f"{label} is required")
    return value.strip()


class WatchlistStore:
    def __init__(self, path=None):
        self.db = connect(path)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    def create(self, name, *, kind="user", source=None):
        name = _required(name, "Watchlist name")
        if kind not in {"user", "system"}:
            raise WatchlistError("Unknown watchlist kind")
        if kind == "system":
            source = _required(source, "System source")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute(
                "INSERT INTO watchlists(name,kind,source) VALUES (?,?,?) "
                "ON CONFLICT(name) DO NOTHING", (name, kind, source))
            row = self._watchlist(name)
            if row["kind"] != kind or row["source"] != source:
                raise WatchlistError("Watchlist already exists with different ownership or source")
            return dict(row)

    def _watchlist(self, name, *, writable=False):
        row = self.db.execute("SELECT * FROM watchlists WHERE name=?",
                              (_required(name, "Watchlist name"),)).fetchone()
        if row is None:
            raise WatchlistError(f"Unknown watchlist: {name}")
        if writable and row["kind"] != "user":
            raise WatchlistError("System watchlists cannot be modified manually")
        return row

    def lists(self):
        return [dict(row) for row in self.db.execute(
            "SELECT w.*, COUNT(m.instrument_id) AS member_count FROM watchlists w "
            "LEFT JOIN watchlist_members m ON m.watchlist_id=w.id "
            "GROUP BY w.id ORDER BY w.name COLLATE NOCASE")]

    def _instrument(self, symbol, asset_type, exchange=None, name=None):
        symbol = _required(symbol, "Symbol").upper()
        asset_type = _required(asset_type, "Asset type").upper()
        exchange = _required(exchange, "Exchange").upper() if exchange is not None else None
        self.db.execute(
            "INSERT INTO instruments(symbol,asset_type,exchange,name) VALUES (?,?,?,?) "
            "ON CONFLICT(asset_type,symbol) DO NOTHING", (symbol, asset_type, exchange, name))
        row = self.db.execute(
            "SELECT * FROM instruments WHERE asset_type=? AND symbol=?", (asset_type, symbol)).fetchone()
        if exchange is not None and row["exchange"] not in (None, exchange):
            raise WatchlistError("Conflicting exchange for instrument identity")
        self.db.execute("UPDATE instruments SET exchange=COALESCE(exchange,?), "
                        "name=COALESCE(name,?) WHERE id=?", (exchange, name, row["id"]))
        return row["id"]

    def register_instrument(self, symbol, *, asset_type="EQUITY", exchange=None, name=None):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            return self._instrument(symbol, asset_type, exchange, name)

    def add(self, watchlist, symbol, *, asset_type="EQUITY", exchange=None, name=None, weight=None):
        if weight is not None and (type(weight) not in (int, float)
                or not math.isfinite(weight) or not 0 <= weight <= 1):
            raise WatchlistError("Weight must be a finite fraction between 0 and 1")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self._watchlist(watchlist, writable=True)
            instrument = self._instrument(symbol, asset_type, exchange, name)
            self.db.execute(
                "INSERT INTO watchlist_members(watchlist_id,instrument_id,weight) VALUES (?,?,?) "
                "ON CONFLICT(watchlist_id,instrument_id) DO NOTHING",
                (row["id"], instrument, weight))
            return instrument

    def remove(self, watchlist, symbol, *, asset_type="EQUITY"):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self._watchlist(watchlist, writable=True)
            return bool(self.db.execute(
                "DELETE FROM watchlist_members WHERE watchlist_id=? AND instrument_id IN "
                "(SELECT id FROM instruments WHERE asset_type=? AND symbol=?)",
                (row["id"], _required(asset_type, "Asset type").upper(),
                 _required(symbol, "Symbol").upper())).rowcount)

    def members(self, watchlist):
        row = self._watchlist(watchlist)
        return [dict(item) for item in self.db.execute(
            "SELECT i.*, m.weight, m.created_at AS member_created_at "
            "FROM watchlist_members m JOIN instruments i ON i.id=m.instrument_id "
            "WHERE m.watchlist_id=? ORDER BY i.symbol,i.asset_type", (row["id"],))]

    def classify(self, instrument_id, *, taxonomy, source, sector=None, industry=None, as_of=None):
        taxonomy = _required(taxonomy, "Taxonomy")
        source = _required(source, "Source")
        if as_of is not None:
            as_of = date.fromisoformat(as_of).isoformat()
        with self.db:
            self.db.execute(
                "INSERT INTO instrument_classifications "
                "(instrument_id,taxonomy,source,sector,industry,as_of) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(instrument_id,taxonomy,source) DO UPDATE SET "
                "sector=excluded.sector,industry=excluded.industry,as_of=excluded.as_of",
                (instrument_id, taxonomy, source, sector, industry, as_of))

    def classifications(self, instrument_id):
        return [dict(row) for row in self.db.execute(
            "SELECT * FROM instrument_classifications WHERE instrument_id=? "
            "ORDER BY taxonomy,source", (instrument_id,))]


    def add_many(self, watchlist, records, *, create=False):
        """Atomically add equity records; existing membership weights are preserved."""
        rows = []
        for record in records:
            symbol = _required(record["symbol"], "Symbol").upper()
            asset_type = _required(record.get("asset_type", "EQUITY"), "Asset type").upper()
            if asset_type != "EQUITY":
                raise WatchlistError("User watchlists support EQUITY instruments")
            weight = record.get("weight")
            if weight is not None and (type(weight) not in (int, float)
                    or not math.isfinite(weight) or not 0 <= weight <= 1):
                raise WatchlistError("Weight must be a finite fraction between 0 and 1")
            rows.append((symbol, asset_type, record.get("exchange"), record.get("name"), weight))
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if create:
                self.db.execute("INSERT INTO watchlists(name,kind) VALUES (?,'user') ON CONFLICT(name) DO NOTHING",
                                (_required(watchlist, "Watchlist name"),))
            row = self._watchlist(watchlist, writable=True)
            added = 0
            for symbol, asset_type, exchange, name, weight in rows:
                ident = self._instrument(symbol, asset_type, exchange, name)
                added += self.db.execute(
                    "INSERT INTO watchlist_members(watchlist_id,instrument_id,weight) VALUES (?,?,?) "
                    "ON CONFLICT(watchlist_id,instrument_id) DO NOTHING",
                    (row["id"], ident, weight)).rowcount
            return added

    def remove_many(self, watchlist, symbols):
        symbols = [_required(symbol, "Symbol").upper() for symbol in symbols]
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self._watchlist(watchlist, writable=True)
            return sum(self.db.execute(
                "DELETE FROM watchlist_members WHERE watchlist_id=? AND instrument_id IN "
                "(SELECT id FROM instruments WHERE asset_type='EQUITY' AND symbol=?)",
                (row["id"], symbol)).rowcount for symbol in symbols)

    def delete(self, watchlist):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self._watchlist(watchlist, writable=True)
            self.db.execute("DELETE FROM watchlists WHERE id=?", (row["id"],))
