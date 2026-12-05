"""Intake and hunt tables (v3 stage 3): shared listings, their history, and
which hunts they land in."""

import pytest
from sqlalchemy import inspect, select

from conftest import hunt_items, load_item

from dealcourier import intake
from dealcourier.connectors import Query, Sighting
from dealcourier.db import hunts
from dealcourier.db.engine import get_engine, get_session
from dealcourier.db.models import Event, Listing, ListingVersion, SearchItem

ZURICH = {"label": "Zürich", "lat": 47.3769, "lon": 8.5417, "radius_km": 3}
AREA = Query("area", ZURICH, {"offer_type": "rent", "categories": ["apartment"]})


@pytest.fixture()
def queued(db, monkeypatch):
    from dealcourier import geo, pipeline

    monkeypatch.setattr(geo, "geocode", lambda text, country=None: None)
    pairs = []
    monkeypatch.setattr(pipeline, "submit", pairs.extend)
    return pairs


def hunt(name="Flat", platforms=("flatfox",), areas=(ZURICH,), **kw) -> int:
    session = get_session()
    try:
        criteria = {"offer_type": "rent", "categories": ["apartment"], "areas": list(areas)} \
            if areas is not None else None
        item = SearchItem(name=name, platforms=list(platforms), property_criteria=criteria, **kw)
        session.add(item)
        session.commit()
        return item.id
    finally:
        session.close()


def flat(pid="1", price=2000, **kw):
    return Sighting(**{"source": "flatfox", "source_id": pid, "url": f"u{pid}", "title": "Flat",
                       "text": "Nice", "price": price, "lat": ZURICH["lat"], "lon": ZURICH["lon"],
                       "attributes": {"offer_type": "rent", "category": "apartment"}, **kw})


def ingest(sightings, query=AREA, hunt_id=None, present=None):
    session = get_session()
    try:
        return intake.ingest(session, intake.Batch(sightings, query, hunt_id, source="flatfox",
                                                   present=present))
    finally:
        session.close()


def rows(model, **where):
    session = get_session()
    try:
        return session.scalars(select(model).filter_by(**where).order_by(model.id)).all()
    finally:
        session.close()


def test_an_area_answer_lands_in_every_hunt_whose_areas_contain_it(queued):
    asking, other = hunt("A"), hunt("B")
    far = hunt("Bern", areas=[{"label": "Bern", "lat": 46.948, "lon": 7.447, "radius_km": 3}])
    goods = hunt("Lamps", platforms=("flatfox",), areas=None)
    matched = ingest([flat()], hunt_id=asking)
    [listing] = rows(Listing)
    assert matched == {asking: [listing.id], other: [listing.id]}
    assert queued == [(asking, listing.id), (other, listing.id)]
    assert hunt_items(far) == [] and hunt_items(goods) == []
    # Stored once, judged per hunt.
    assert load_item(asking, listing.id).state == load_item(other, listing.id).state == "new"


def test_a_text_answer_only_lands_in_the_hunt_that_asked(queued):
    asking, other = hunt("A"), hunt("B")
    matched = ingest([flat()], Query("text", {"term": "flat"}), hunt_id=asking)
    assert list(matched) == [asking] and hunt_items(other) == []
    assert load_item(asking, matched[asking][0]).search_term is None  # no term passed


def test_a_hunt_that_does_not_use_the_source_is_not_matched(queued):
    asking, other = hunt("A"), hunt("B", platforms=("realadvisor",))
    assert list(ingest([flat()], hunt_id=asking)) == [asking]


def test_seeing_a_listing_again_records_only_what_changed(queued):
    asking = hunt()
    ingest([flat(price=2000)], hunt_id=asking)
    queued.clear()
    assert ingest([flat(price=1900, text="")], hunt_id=asking) == {}
    assert queued == []  # not new to the hunt, and never re-judged by itself (D10)
    [listing] = rows(Listing)
    # An empty field never erases a known one.
    assert (listing.price, listing.text) == (1900, "Nice")
    [version] = rows(ListingVersion)
    assert version.changed == {"price": [2000, 1900]}
    assert [(e.type, e.detail) for e in rows(Event)] == [
        ("new", None), ("price", {"from": 2000, "to": 1900})]


def test_a_whole_scope_answer_marks_the_missing_gone_and_they_come_back(queued):
    asking = hunt()
    outside = flat("9", lat=ZURICH["lat"] + 0.2)  # stored, but outside this query's circle
    ingest([flat("1"), flat("2"), outside], hunt_id=asking)
    ingest([flat("1")], hunt_id=asking, present={"1"})
    status = {l.source_id: l.status for l in rows(Listing)}
    assert status == {"1": "active", "2": "gone", "9": "active"}
    # A partial answer (no `present`) says nothing about absence.
    ingest([], hunt_id=asking)
    ingest([flat("2")], hunt_id=asking)
    assert rows(Listing, source_id="2")[0].status == "active"
    assert [e.type for e in rows(Event, listing_id=rows(Listing, source_id="2")[0].id)] == \
        ["new", "gone", "back"]


def test_an_unmatched_inbox_listing_is_not_stored(queued):
    hunt()
    ingest([flat(lat=46.0, lon=7.0)], Query("inbox"))
    assert rows(Listing) == []


def test_hunt_tables_live_and_die_with_their_hunt(queued):
    hunt_id = hunt()
    engine = get_engine()
    assert hunts.name(hunt_id) in inspect(engine).get_table_names()
    with engine.begin() as conn:
        hunts.add_column(conn, hunt_id, "balcony", "bool")
    session = get_session()
    hunts.hide(session, hunt_id, "balcony")
    session.commit()
    assert session.get(SearchItem, hunt_id).config["hidden_columns"] == ["balcony"]
    assert "balcony" in {c["name"] for c in inspect(engine).get_columns(hunts.name(hunt_id))}

    ingest([flat()], hunt_id=hunt_id)
    session.delete(session.get(SearchItem, hunt_id))
    session.commit()
    session.close()
    assert hunts.name(hunt_id) not in inspect(engine).get_table_names()
    assert len(rows(Listing)) == 1  # the shared listing stays (directive 2)
