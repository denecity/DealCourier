"""Presets and drafting a hunt from a description (v3 stage 10).

A preset only pre-fills a hunt; what it then runs on is its stored
configuration. Drafting starts from a preset and fills in the rest, and what
the model says is clamped to what the hunt can actually run.
"""

import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from conftest import admin_id, as_admin
from dealcourier import geo
from dealcourier.ai import generation
from dealcourier.connectors.flatfox import Flatfox
from dealcourier.connectors.tutti import Tutti
from dealcourier.db.engine import get_session
from dealcourier.db.models import Place, SearchItem
from dealcourier.pipeline import config, metrics, presets
from dealcourier.scheduler.runner import Worker
from dealcourier.web import generation_jobs


@pytest.fixture()
def client(db):
    from dealcourier.web.routers import search_items

    app = FastAPI()
    app.include_router(search_items.router, prefix="/api")
    generation_jobs.reset()
    yield TestClient(as_admin(app))
    generation_jobs.reset()


def test_each_preset_creates_a_hunt_that_runs_on_its_configuration(client):
    listed = {p["name"] for p in client.get("/api/search-items/presets").json()}
    assert listed == {"flat", "item", "job"}
    made = {p: client.post("/api/search-items", json={"name": p, "preset": p}).json() for p in listed}

    flat, item, job = made["flat"], made["item"], made["job"]
    assert flat["generators"] == ["areas"] and "photo_markers" in flat["components"]
    assert {"rooms", "condition"} <= {m["name"] for m in flat["markers"]}
    assert [r["name"] for r in flat["ratings"]] == ["location", "home"]
    assert item["generators"] == ["terms"] and item["markers"] == [] and item["platforms"] == ["tutti"]
    assert item["property_criteria"] is None
    # A job is searched by terms, has places to travel to, and no price to require.
    assert job["generators"] == ["terms"] and "travel" in job["components"]
    assert "location_report" not in job["components"] and job["include_free"] is True
    assert job["property_criteria"]["anchors"] == [] and job["platforms"] == ["tutti", "anibis"]
    assert {"salary", "workload_pct"} <= {m["name"] for m in job["markers"]}
    assert "flatfox" not in job["sources_allowed"]


def test_given_fields_win_over_the_preset(client):
    created = client.post("/api/search-items", json={
        "name": "Lamps", "preset": "item", "platforms": ["ricardo"],
        "ratings": [{"name": "style", "question": "mid-century"}], "custom_filters": ["Is it a lamp?"],
    }).json()
    assert created["platforms"] == ["ricardo"]
    assert [r["name"] for r in created["ratings"]] == ["style"]
    assert [(m["name"], m["require"]) for m in created["markers"]] == [("filter_1", True)]


def test_filter_questions_replace_their_markers_and_keep_the_rest(client):
    hunt = client.post("/api/search-items", json={"name": "Lamps", "markers": [
        {"name": "brass", "type": "yes/no", "question": "Brass?"}], "custom_filters": ["Lamp?"]}).json()
    updated = client.put(f"/api/search-items/{hunt['id']}", json={"custom_filters": ["Works?", "Lamp?"]}).json()
    assert [(m["name"], m["question"]) for m in updated["markers"]] == [
        ("filter_1", "Works?"), ("filter_2", "Lamp?"), ("brass", "Brass?")]


def test_a_hunt_inserted_without_a_configuration_runs_on_its_presets(db):
    """Not through the API, which always writes one: a flat with places,
    else an item; what configuration it was given stays."""
    session = get_session()
    flat = SearchItem(name="Flat", property_criteria={})
    lamps = SearchItem(name="Lamps", config={"display": ["price"]})
    session.add_all([flat, lamps])
    session.commit()
    assert flat.config["preset"] == "flat" and flat.config["generators"] == ["areas"]
    assert "photo_markers" in config.components(flat)
    assert lamps.config["preset"] == "item" and lamps.config["display"] == ["price"]
    session.close()


def test_the_scheduler_asks_by_the_hunts_generators():
    flat = SimpleNamespace(config={"generators": ["areas"]})
    job = SimpleNamespace(config={"generators": ["terms"]})
    assert Worker.generator(SimpleNamespace(cls=Tutti), flat) == "area_query"
    assert Worker.generator(SimpleNamespace(cls=Tutti), job) == "text_query"
    assert Worker.generator(SimpleNamespace(cls=Flatfox), job) is None


def test_a_job_checks_travel_limits_without_place_rules():
    hunt = SimpleNamespace(config=presets.PRESETS["job"]["config"], include_auctions=True, include_free=True,
                           min_price=None, max_price=None, max_distance_km=None, min_profit=None,
                           min_value_factor=None,
                           property_criteria={"anchors": [{"label": "Office", "lat": 47.4, "lon": 8.5}]})
    assert config.rules(hunt) == {}
    plan = metrics.plan(metrics.of(hunt), presets.PRESETS["job"]["config"]["components"])
    assert [m["name"] for m, _ in plan["location_rules"]] == ["commutes_ok"]
    assert plan["rules"] == []


# ─── Drafting ──────────────────────────────────────────────────────────────

DRAFT = {
    "preset": "flat", "name": "3.5 rooms near the office", "sources": ["flatfox", "ricardo"],
    "criteria": {"rooms_min": 3.5, "price_max": 3000, "areas": "ignored"},
    "areas": [{"place": "Winterthur", "radius_km": 99}, {"place": "Atlantis"}],
    "places": [{"place": "office", "max_minutes": 30}, {"place": "Bern Bahnhof"}],
    "markers": [{"name": "quiet", "type": "yes/no", "question": "Is it quiet?", "require": True},
                {"name": "rooms", "type": "number", "question": "Rooms?", "sources": ["text"]},
                {"name": "bad name", "type": "text", "question": "?"}],
    "ratings": [{"name": "light", "question": "daylight", "weight": 2}],
    "target_per_day": 2, "eval_hint": "  Quiet matters.  ", "search_terms_general_count": 900,
}


def fake_resolve(monkeypatch):
    spots = {"Winterthur": (47.5, 8.72), "Bern Bahnhof": (46.95, 7.44)}
    monkeypatch.setattr(geo, "resolve", lambda text, country=None: (
        {"lat": spots[text][0], "lon": spots[text][1], "country": "CH", "label": text}
        if text in spots else None))


def test_a_draft_is_clamped_to_what_its_preset_can_run(monkeypatch):
    fake_resolve(monkeypatch)
    office = SimpleNamespace(label="Office", lat=47.39, lon=8.51, country="CH")
    fields = generation.hunt_fields(DRAFT, "a flat", {"office": office}, "CH")

    assert fields["preset"] == "flat" and fields["platforms"] == ["flatfox"]
    c = fields["property_criteria"]
    assert c["rooms_min"] == 3.5 and c["offer_type"] == "rent"
    assert [(a["label"], a["radius_km"]) for a in c["areas"]] == [("Winterthur", 60.0)]   # Atlantis: nowhere
    assert [(a["label"], a["max_minutes"]) for a in c["anchors"]] == [("Office", 30), ("Bern Bahnhof", None)]
    names = [m["name"] for m in fields["markers"]]
    assert "quiet" in names and "bad name" not in names and names.count("rooms") == 1
    assert next(m for m in fields["markers"] if m["name"] == "rooms")["question"] == "Rooms?"
    assert fields["ratings"] == [{"name": "light", "question": "daylight", "weight": 2.0}]
    assert fields["decide"] == {"target_per_day": 2.0} and fields["eval_hint"] == "Quiet matters."
    assert "search_terms_general_count" in fields and fields["search_terms_general_count"] == 200


def test_an_item_draft_never_asks_the_photos(monkeypatch):
    fields = generation.hunt_fields({"preset": "nonsense", "name": "Lamps", "markers": [
        {"name": "brass", "type": "yes/no", "question": "Brass?", "sources": ["photos"]}]}, "lamps", {}, None)
    assert fields["preset"] == "item" and "property_criteria" not in fields
    assert fields["markers"][0]["sources"] == ["text"]


def test_describe_a_hunt_creates_the_drafted_hunt(client, monkeypatch):
    fake_resolve(monkeypatch)
    from dealcourier.ai.prompts import seed_default_prompts

    seed_default_prompts()
    session = get_session()
    session.add(Place(user_id=admin_id(), label="Office", lat=47.39, lon=8.51, country="CH"))
    session.commit()
    session.close()
    asked = []
    monkeypatch.setattr(generation, "single_message", lambda system, user_content, **kw: (
        asked.append(user_content) or DRAFT))

    job = client.post("/api/search-items/generate", json={"prompt": "3.5 rooms near my office"}).json()
    for _ in range(300):
        jobs = client.get("/api/search-items/generate").json()["jobs"]
        if jobs[0]["status"] != "running":
            break
        time.sleep(0.01)
    assert jobs[0]["status"] == "done", jobs
    hunt = next(h for h in client.get("/api/search-items").json() if h["id"] == jobs[0]["item_id"])
    assert hunt["name"] == "3.5 rooms near the office" and hunt["preset"] == "flat"
    assert hunt["decide"]["target_per_day"] == 2 and "quiet" in [m["name"] for m in hunt["markers"]]
    # The office anchor is the user's own place, not a copy of it.
    assert [a["label"] for a in hunt["property_criteria"]["anchors"]] == ["Office", "Bern Bahnhof"]
    session = get_session()
    assert session.query(Place).filter(Place.label == "Office").count() == 1
    session.close()
    assert "Office" in asked[0] and "job" in asked[0] and job["status"] == "running"


def test_travel_times_need_no_location_report(monkeypatch):
    """A job has places to travel to but no location report to hang them on."""
    from dealcourier.pipeline.components import Travel
    from dealcourier.realestate import location

    monkeypatch.setattr(location, "commutes", lambda lat, lon, anchors, country: [
        {"label": a.label, "minutes": 25} for a in anchors])
    ctx = SimpleNamespace(criteria=config.Criteria.from_dict({"anchors": [
        {"label": "Office", "lat": 47.4, "lon": 8.5}]}))
    item = SimpleNamespace(lat=47.5, lon=8.7, country="CH", geo_report=None)
    Travel().run(item, ctx)
    assert item.office_min == 25 and item.geo_report == {"commutes": [{"label": "Office", "minutes": 25}]}
