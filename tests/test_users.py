"""Users and ownership (v3 stage 1).

The contract: user B can neither see nor change user A's hunts or listings,
through any API route. The MCP side of the same contract is in
test_mcp_mount.py, over real HTTP.
"""

import pytest
from conftest import add_listing, load_item
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dealcourier import users
from dealcourier.config import set_config_value
from dealcourier.db.engine import get_session
from dealcourier.db.models import Place, SearchItem, User
from dealcourier.geo import haversine_km
from dealcourier.web.auth import current_user_id

A, B = "a@example.org", "b@example.org"


@pytest.fixture()
def world(db):
    """A owns a goods hunt and a home hunt, each with a listing; B owns one hunt."""
    set_config_value("allowed_emails", f"{A}, {B}")
    session = get_session()
    try:
        users.sync(session)
        a, b = (users.user_id_for_email(session, e) for e in (A, B))
        goods = SearchItem(name="A lamps", owner_id=a)
        home = SearchItem(name="A flat", owner_id=a, property_criteria={})
        theirs = SearchItem(name="B bikes", owner_id=b)
        session.add_all([goods, home, theirs])
        session.commit()
        lamp = add_listing(session, goods.id, title="lamp", price=10, passed_filters=True)
        flat = add_listing(session, home.id, platform="flatfox", title="flat", price=2000,
                           property_details={"offer_type": "rent"})
        return dict(a=a, b=b, goods=goods.id, home=home.id, theirs=theirs.id,
                    lamp=lamp, flat=flat)
    finally:
        session.close()


def client_as(user_id):
    from dealcourier.web.routers import hunts, search_items

    app = FastAPI()
    for module in (hunts, search_items):
        app.include_router(module.router, prefix="/api")
    app.dependency_overrides[current_user_id] = lambda: user_id
    return TestClient(app)


def test_b_cannot_see_as_hunts_or_listings(world, per_user):
    b = client_as(world["b"])
    assert [h["name"] for h in b.get("/api/search-items").json()] == ["B bikes"]
    assert [h["name"] for h in b.get("/api/hunts").json()] == ["B bikes"]
    for path in (f"/api/hunts/{world['goods']}/items", f"/api/hunts/{world['goods']}/items?points=true",
                 f"/api/hunts/{world['goods']}/items/{world['lamp']}",
                 f"/api/hunts/{world['home']}/items/{world['flat']}", f"/api/hunts/{world['goods']}/pipeline",
                 f"/api/hunts/{world['home']}/heat", f"/api/search-items/{world['goods']}/terms",
                 f"/api/search-items/{world['goods']}/calibration?target=2"):
        assert "error" in b.get(path).json(), path


def test_b_cannot_change_as_hunts_or_listings(world, per_user):
    b = client_as(world["b"])
    assert "error" in b.put(f"/api/search-items/{world['goods']}", json={"name": "B's now"}).json()
    assert "error" in b.delete(f"/api/search-items/{world['goods']}").json()
    assert "error" in b.post(f"/api/listings/{world['lamp']}/triage", json={"dismissed": True}).json()
    assert "error" in b.post(f"/api/listings/{world['lamp']}/triage?hunt_id={world['goods']}",
                             json={"note": "mine"}).json()
    assert "error" in b.post(f"/api/hunts/{world['home']}/items/{world['flat']}/rejudge").json()
    assert "error" in b.post(f"/api/search-items/{world['goods']}/rejudge").json()

    session = get_session()
    try:
        hunt = session.get(SearchItem, world["goods"])
        assert hunt.name == "A lamps"
    finally:
        session.close()
    lamp = load_item(world["goods"], world["lamp"])
    assert lamp.dismissed_at is None and lamp.state == "passed"


def test_a_still_sees_and_changes_their_own(world, per_user):
    a = client_as(world["a"])
    assert {h["name"] for h in a.get("/api/search-items").json()} == {"A lamps", "A flat"}
    assert [r["title"] for r in a.get(f"/api/hunts/{world['goods']}/items").json()["rows"]] == ["lamp"]
    assert a.post(f"/api/listings/{world['lamp']}/triage", json={"shortlisted": True}).json()["shortlisted"]


def test_shared_everyone_signed_in_sees_and_changes_every_hunt(world):
    from dealcourier.web import auth

    b = client_as(world["b"])
    assert {h["name"] for h in b.get("/api/search-items").json()} == {"A lamps", "A flat", "B bikes"}
    assert {h["name"] for h in b.get("/api/hunts").json()} == {"A lamps", "A flat", "B bikes"}
    assert [r["title"] for r in b.get(f"/api/hunts/{world['goods']}/items").json()["rows"]] == ["lamp"]
    assert b.put(f"/api/search-items/{world['goods']}", json={"name": "Lamps"}).json()["name"] == "Lamps"
    assert b.post(f"/api/listings/{world['lamp']}/triage?hunt_id={world['goods']}",
                  json={"shortlisted": True}).json()["shortlisted"]
    assert auth.require_admin(world["b"]) == world["b"]      # global settings too
    session = get_session()
    try:
        assert session.get(SearchItem, world["goods"]).owner_id == world["a"]   # the marker stays
    finally:
        session.close()


def test_a_new_hunt_belongs_to_whoever_made_it(world):
    b = client_as(world["b"])
    made = b.post("/api/search-items", json={"name": "B's second"}).json()
    session = get_session()
    try:
        assert session.get(SearchItem, made["id"]).owner_id == world["b"]
    finally:
        session.close()


def test_a_listing_both_users_hunts_matched_is_triaged_apart(world, per_user):
    """Listings are shared; what each hunt makes of one is not."""
    from dealcourier.db import hunts

    session = get_session()
    try:
        hunts.match(session, world["theirs"], {world["lamp"]: {}})
        session.commit()
    finally:
        session.close()
    b = client_as(world["b"])
    rows = b.get(f"/api/hunts/{world['theirs']}/items?show=new").json()["rows"]
    assert [r["title"] for r in rows] == ["lamp"]
    assert b.post(f"/api/listings/{world['lamp']}/triage", json={"dismissed": True}).json()["dismissed"]
    assert load_item(world["theirs"], world["lamp"]).dismissed_at is not None
    assert load_item(world["goods"], world["lamp"]).dismissed_at is None


# ─── Seeding ─────────────────────────────────────────────────────────

def test_users_are_seeded_from_the_allowlist_and_the_first_is_admin(world):
    session = get_session()
    try:
        rows = {u.email: u.is_admin for u in session.query(User)}
    finally:
        session.close()
    assert rows == {A: True, B: False}


def test_a_fresh_install_gets_a_placeholder_owner_that_becomes_the_first_address(db):
    session = get_session()
    try:
        assert [u.email for u in session.query(User)] == [users.PLACEHOLDER_EMAIL]
        hunt = SearchItem(name="made before sign-in was set up")
        session.add(hunt)
        session.commit()
        set_config_value("allowed_emails", A)
        users.sync(session)
        assert [u.email for u in session.query(User)] == [A]
        assert session.get(SearchItem, hunt.id).owner_id == users.user_id_for_email(session, A)
    finally:
        session.close()


# ─── Places ──────────────────────────────────────────────────────────

def test_home_is_per_user(world):
    zurich = users.home(world["a"])
    assert haversine_km(*zurich, 47.3769, 8.5417) < 2       # the admin's, set by the db fixture
    session = get_session()
    try:
        users.set_home(session, world["b"], 46.0037, 8.9511)  # Lugano
        session.commit()
    finally:
        session.close()
    assert users.home(world["b"]) == (46.0037, 8.9511)
    assert users.home(world["a"]) == zurich


def test_anchors_are_stored_as_places_and_read_back_whole(world):
    a = client_as(world["a"])
    office = {"label": "Office", "lat": 47.39, "lon": 8.51, "max_minutes": 25}
    saved = a.put(f"/api/search-items/{world['home']}",
                  json={"property_criteria": {"anchors": [office]}}).json()
    anchor = saved["property_criteria"]["anchors"][0]
    assert (anchor["label"], anchor["lat"], anchor["max_minutes"]) == ("Office", 47.39, 25)

    session = get_session()
    try:
        stored = session.get(SearchItem, world["home"]).property_criteria["anchors"]
        assert stored == [{"max_minutes": 25, "weight": 1.0, "place_id": anchor["place_id"]}]
        place = session.get(Place, anchor["place_id"])
        assert (place.user_id, place.label) == (world["a"], "Office")
    finally:
        session.close()
    # Saving the same anchor again reuses the place rather than piling up copies.
    a.put(f"/api/search-items/{world['home']}", json={"property_criteria": {"anchors": [anchor]}})
    session = get_session()
    try:
        assert session.query(Place).filter_by(label="Office").count() == 1
    finally:
        session.close()


def test_the_gate_resolves_who_is_asking(world, per_user):
    from fastapi import HTTPException
    from starlette.requests import Request

    from dealcourier.web import auth

    assert auth._resolve_user(B) == world["b"]
    assert auth._resolve_user(None) == world["a"]       # anonymous localhost = admin
    # A route reached without the gate is nobody, never "anyone".
    with pytest.raises(HTTPException):
        auth.current_user_id(Request({"type": "http", "state": {}}))
    with pytest.raises(HTTPException):
        auth.require_admin(world["b"])
