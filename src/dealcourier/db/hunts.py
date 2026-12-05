"""Each hunt's own table, `hunt_<id>`: one row per listing the hunt matched.

The row is the hunt's view of a shared listing (v3 roadmap §3, D7): its state,
the user's triage, and a real column per pipeline output. Tables are created
with their hunt, gain columns with `add_column`, hide columns instead of
dropping them, and are dropped only with the hunt itself (directive 2).

`Item` is one listing as one hunt has it, what the pipeline, alerts and triage
work on.
"""

from sqlalchemy import (JSON, Boolean, Column, DateTime, Float, Integer, MetaData, String,
                        Table, Text, event, inspect, select, text, update)

from dealcourier.db.models import Event, Listing, SearchItem
from dealcourier.timeutil import utc_now

TYPES = {"int": (Integer, "INTEGER"), "float": (Float, "FLOAT"), "str": (String, "VARCHAR"),
         "text": (Text, "TEXT"), "bool": (Boolean, "BOOLEAN"), "datetime": (DateTime, "DATETIME"),
         # NULL stays SQL NULL rather than the JSON text 'null'.
         "json": (JSON(none_as_null=True), "JSON")}

# Every hunt table has these. state: new | rejected | failed | passed;
# rejected_by: the component that decided it; stage: the Shortlist board
# column (contacted | viewing | applied | done | missed); search_term and is_relevant:
# the query that found it and whether it was what was hunted (term scoring,
# hunt health). Components add the columns they produce.
COLUMNS = {"matched_at": "datetime", "state": "str", "reject_reason": "text", "seen_at": "datetime",
        "shortlisted_at": "datetime", "unpassed_at": "datetime", "dismissed_at": "datetime",
        "notified_at": "datetime", "pipeline_version": "int", "rank": "float", "percentile": "float",
           "rarity_days": "float", "rejected_by": "str", "stage": "str", "search_term": "str",
           "is_relevant": "bool", "relevance_reason": "text"}
# What v1 wrote and nothing reads any more: hidden in the tables that have them.
RETIRED = ("score", "components", "component_values")

_tables: dict[int, Table] = {}


def name(hunt_id: int) -> str:
    return f"hunt_{int(hunt_id)}"


def create(conn, hunt_id: int) -> None:
    conn.execute(text(f"CREATE TABLE IF NOT EXISTS {name(hunt_id)} ("
                      "listing_id INTEGER PRIMARY KEY REFERENCES listings(id))"))
    existing = {c["name"] for c in inspect(conn).get_columns(name(hunt_id))}
    for column, kind in COLUMNS.items():
        if column not in existing:
            add_column(conn, hunt_id, column, kind)


def add_column(conn, hunt_id: int, column: str, kind: str) -> None:
    if not column.isidentifier():
        raise ValueError(f"bad column name {column!r}")
    existing = {c["name"] for c in inspect(conn).get_columns(name(hunt_id))}
    if column not in existing:
        default = " NOT NULL DEFAULT 'new'" if column == "state" else ""
        conn.execute(text(f"ALTER TABLE {name(hunt_id)} ADD COLUMN {column} {TYPES[kind][1]}{default}"))
        _tables.pop(hunt_id, None)


def hide(session, hunt_id: int, column: str) -> None:
    """Hidden, never dropped, while the hunt lives: its values stay queryable."""
    hunt = session.get(SearchItem, hunt_id)
    config = dict(hunt.config or {})
    config["hidden_columns"] = sorted(set(config.get("hidden_columns") or []) | {column})
    hunt.config = config


def drop(conn, hunt_id: int) -> None:
    conn.execute(text(f"DROP TABLE IF EXISTS {name(hunt_id)}"))
    conn.execute(text("DELETE FROM judgements WHERE hunt_id = :h"), {"h": hunt_id})
    conn.execute(text("DELETE FROM triage_log WHERE hunt_id = :h"), {"h": hunt_id})
    # Or a new hunt that is given this id would alert whoever followed the old one.
    conn.execute(text("DELETE FROM push_hunts WHERE hunt_id = :h"), {"h": hunt_id})
    _tables.pop(hunt_id, None)


def table(conn, hunt_id: int) -> Table | None:
    """The hunt's table as a Core `Table`, or None if it has none."""
    cached = _tables.get(hunt_id)
    if cached is not None:
        return cached
    columns = inspect(conn).get_columns(name(hunt_id))
    if not columns:
        return None
    by_sql = {sql: t for t, sql in TYPES.values()}
    built = Table(name(hunt_id), MetaData(), *[
        Column(c["name"], Integer, primary_key=True) if c["name"] == "listing_id" else
        Column(c["name"], TYPES[COLUMNS[c["name"]]][0] if c["name"] in COLUMNS
               else by_sql.get(str(c["type"]), c["type"]))
        for c in columns])
    _tables[hunt_id] = built
    return built


@event.listens_for(SearchItem, "before_insert")
def _configured(_mapper, _conn, hunt) -> None:
    from dealcourier.pipeline import presets

    presets.fill(hunt)


@event.listens_for(SearchItem, "after_insert")
def _created(_mapper, conn, hunt) -> None:
    create(conn, hunt.id)


@event.listens_for(SearchItem, "after_delete")
def _deleted(_mapper, conn, hunt) -> None:
    drop(conn, hunt.id)


def match(session, hunt_id: int, rows: dict[int, dict]) -> list[int]:
    """Add listings (id -> initial column values) to a hunt; returns the ids
    that were not in it yet. Rows already there are left alone."""
    t = table(session.connection(), hunt_id)
    if t is None or not rows:
        return []
    known = set(session.scalars(select(t.c.listing_id).where(t.c.listing_id.in_(list(rows)))))
    new = [i for i in rows if i not in known]
    if new:
        session.execute(t.insert(), [{"matched_at": utc_now(), **rows[i], "listing_id": i,
                                      "state": "new"} for i in new])
    return new


def set_values(session, hunt_id: int, listing_id: int, **values) -> None:
    t = table(session.connection(), hunt_id)
    session.execute(update(t).where(t.c.listing_id == listing_id).values(**values))


# ─── One listing as one hunt has it ────────────────────────────────

class Item:
    """A shared listing as one hunt sees it: the listing's fields, then its
    attributes, read like fields (`item.rooms`), then the hunt's own columns.

    Only hunt columns can be set, including ones a pipeline component added;
    `commit()` writes them to the hunt's table. Anything the listing and the
    hunt do not have reads as None: a column a component has not added yet is
    an answer nobody has given.
    """

    def __init__(self, session, hunt_id: int | None, listing: dict, row: dict):
        self.__dict__.update(_s=session, hunt_id=hunt_id, _listing=dict(listing),
                             _row=dict(row), _dirty=set())

    def __getattr__(self, key):
        d = self.__dict__
        if key in d["_row"]:
            return d["_row"][key]
        if key in d["_listing"]:
            return d["_listing"][key]
        return (d["_listing"].get("attributes") or {}).get(key)

    def __setattr__(self, key, value):
        if key not in self._row:
            raise AttributeError(f"{key} is not a column of {name(self.hunt_id)}")
        self._row[key] = value
        self._dirty.add(key)

    @property
    def thumbnail(self) -> str | None:
        return (self.attributes or {}).get("thumbnail") or next(iter(self.images or []), None)

    @property
    def price_history(self) -> list[dict]:
        if self._s is None:
            return []
        rows = self._s.scalars(select(Event).where(Event.listing_id == self.id,
                                                   Event.type == "price").order_by(Event.at))
        return [{"price": e.detail.get("from"), "until": e.at.date().isoformat()} for e in rows]

    def add_facts(self, **facts) -> None:
        """Facts the model read out of the text (rooms, floor, ...) go to the
        shared listing, where every hunt benefits from them."""
        listing = self._s.get(Listing, self.id)
        if "address" in facts:
            listing.address = self._listing["address"] = facts.pop("address")
        listing.attributes = self._listing["attributes"] = {**(listing.attributes or {}), **facts}

    def commit(self) -> None:
        if self._dirty:
            set_values(self._s, self.hunt_id, self.id, **{k: self._row[k] for k in self._dirty})
            self._dirty.clear()
        self._s.commit()


def load(session, hunt_id: int, listing_id: int) -> Item | None:
    """One listing as one hunt has it, with every column the hunt's table has."""
    t = table(session.connection(), hunt_id)
    if t is None:
        return None
    row = session.execute(select(t).where(t.c.listing_id == listing_id)).mappings().first()
    listing = session.execute(select(Listing.__table__).where(Listing.id == listing_id)).mappings().first()
    if row is None or listing is None:
        return None
    return Item(session, hunt_id, listing, {k: v for k, v in row.items() if k != "listing_id"})
