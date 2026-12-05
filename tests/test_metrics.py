"""Metrics (docs/metrics-spec.md): formulas, gates where their inputs are
known, values on the card and in the list, editing, and the migration from
markers, ratings and threshold fields."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from conftest import add_listing, as_admin, fake_model, load_item, v1_listing
from dealcourier import pipeline
from dealcourier.db.engine import get_session
from dealcourier.db.models import SearchItem
from dealcourier.pipeline import config, metrics

ENV = metrics.Env()


def calc(formula, **fields):
    return metrics.evaluate(formula, SimpleNamespace(**fields), ENV)


# ─── Formulas ───────────────────────────────────────────────────────

def test_a_formula_reads_the_listing_and_a_missing_input_has_no_value():
    assert calc("price / living_area_m2", price=2400, living_area_m2=80) == 30
    assert calc("price / living_area_m2", price=2400, living_area_m2=None) is None
    assert calc("price / living_area_m2", price=2400) is None          # a field it does not have
    assert calc("price / living_area_m2", price=2400, living_area_m2=0) is None
    assert calc("round(price / rooms, 0)", price=1000, rooms=3) == 333
    assert calc("coalesce(floor, 0) + 1", floor=None) == 1
    assert calc("max(a, b)", a=1, b=None) is None and calc("max(a, b)", a=1, b="7") == 7


def test_conditions_and_logic_know_what_they_do_not_know():
    assert calc("price > 0", price=10) is True and calc("price > 0", price=None) is None
    assert calc("cheap if price < 100 else 0", price=50, cheap=5) == 5
    assert calc("1 if price < 100 else 0", price=None) is None
    assert calc("a or b", a=True, b=None) is True and calc("a or b", a=False, b=None) is None
    assert calc("a and b", a=False, b=None) is False and calc("a and b", a=True, b=None) is None
    assert calc('category in ["apartment", "house"]', category="house") is True
    assert calc("not furnished", furnished=None) is None
    assert calc("x == true", x=True) is True


@pytest.mark.parametrize("formula", [
    "price.__class__", "__import__('os')", "open('x')", "[x for x in y]", "lambda: 1", "price[0]",
    "a := 1", "f'{price}'", "_secret", "round(price, digits=1)", "abs(1, 2)", "",
])
def test_anything_but_arithmetic_is_refused(formula):
    with pytest.raises(metrics.MetricError):
        metrics.parse(formula)


def test_functions_read_the_location_and_the_hunt():
    report = {"road_noise_db": 58, "oev_class": "B", "oev_checked": True,
              "commutes": [{"label": "Office", "minutes": 40, "max_minutes": 30}]}
    assert calc('report("road_noise_db")', geo_report=report) == 58
    assert calc("transit_class()", geo_report=report) == "B"
    assert calc("transit_class()", geo_report={"oev_class": None, "oev_checked": True}) == "none"
    assert calc("transit_class()", geo_report={}) is None
    assert calc("commutes_ok()", geo_report=report) is False and calc("commutes_ok()", geo_report={}) is None
    hunt = SimpleNamespace(property_criteria={"areas": [{"label": "Zurich", "lat": 47.37, "lon": 8.54,
                                                         "radius_km": 3}]}, config=None)
    env = metrics.Env.of(hunt)
    assert metrics.evaluate("in_areas()", SimpleNamespace(lat=47.37, lon=8.55), env) is True
    assert metrics.evaluate("in_areas()", SimpleNamespace(lat=47.5, lon=8.72), env) is False


# ─── The metric ─────────────────────────────────────────────────────

def test_a_list_is_checked_whole():
    ok = metrics.validate([{"name": "ppm", "formula": "price / living_area_m2", "pass": {"max": 35},
                            "pin": True, "unit": "per m²"}])
    assert ok[0]["type"] == "number" and ok[0]["pass"] == {"max": 35.0} and ok[0]["pin"] is True
    for bad, says in (([{"name": "a b", "formula": "1"}], "usable name"),
                      ([{"name": "x", "formula": "1"}, {"name": "x", "formula": "2"}], "own name"),
                      ([{"name": "x"}], "formula or a question"),
                      ([{"name": "x", "formula": "price.real"}], "not allowed"),
                      ([{"name": "state", "formula": "1"}], "already a field"),
                      ([{"name": "x", "type": "choice", "ask": "Which?"}], "choices")):
        with pytest.raises(metrics.MetricError, match=says):
            metrics.validate(bad)
    # A formula of exactly a field's name shows that field.
    assert metrics.validate([{"name": "price", "formula": "price", "pass": {"max": 10}}])


def test_gates_say_why():
    m = metrics.normalize({"name": "ppm", "label": "Price per m²", "formula": "1", "unit": "per m²",
                           "decimals": 1, "pass": {"max": 35}})
    assert metrics.check(m, 38.25) == "Price per m² 38.2 per m² above 35.0 per m²"
    assert metrics.check(m, 30) is None and metrics.check(m, None) is metrics.UNKNOWN
    asked = metrics.normalize({"name": "works", "type": "bool", "ask": "Does it work?", "pass": {"is": True}})
    assert metrics.check(asked, False) == "no: Does it work?"
    choice = metrics.normalize({"name": "t", "label": "Transit", "type": "choice", "formula": "1",
                                "pass": {"in": ["A", "B"]}})
    assert metrics.check(choice, "C") == "Transit C not in A, B" and metrics.check(choice, "b") is None


# ─── Where gates run ────────────────────────────────────────────────

FLAT_STEPS = ["geocode", "rules", "comparables", "location_report", "travel", "location_rules",
              "ai_extract", "marker_rules", "photo_markers", "ai_judge", "decide", "route"]


def staged(raw):
    found = metrics.validate(raw)
    return {stage: [(m["name"], last) for m, last in gates] for stage, gates in metrics.plan(found, FLAT_STEPS).items()}


def test_each_gate_runs_as_early_as_its_inputs_are_known():
    plan = staged([
        {"name": "price", "formula": "price", "pass": {"max": 3000}},
        {"name": "noise", "formula": 'report("road_noise_db")', "pass": {"max": 55}},
        {"name": "balcony", "type": "bool", "ask": "Balcony?", "sources": ["text"], "pass": {"is": True}},
        {"name": "light", "type": "number", "ask": "Light 1-5", "sources": ["photos"], "pass": {"min": 2}},
        {"name": "deal", "formula": "value_factor", "pass": {"min": 1.1}},
        {"name": "good", "type": "score", "ask": "how good", "pass": {"min": 50}},
        {"name": "info", "formula": "price / 2"},
    ])
    assert plan == {"rules": [("price", True)], "location_rules": [("noise", True)],
                    "marker_rules": [("balcony", True)],
                    "decide": [("light", True), ("deal", True), ("good", True)]}


def test_a_fact_the_text_may_still_give_is_checked_again_and_only_then_fails_unknown():
    plan = staged([
        {"name": "rooms", "type": "number", "ask": "Rooms?", "sources": ["listing", "text"],
         "pass": {"min": 3}, "if_unknown": "fail"},
        {"name": "ppm", "formula": "price / rooms", "pass": {"max": 900}},
    ])
    assert plan["rules"] == [("rooms", False), ("ppm", False)]
    assert plan["marker_rules"] == [("rooms", True), ("ppm", True)]


# ─── Through the pipeline ───────────────────────────────────────────

@pytest.fixture()
def client(db):
    from dealcourier.ai.prompts import seed_default_prompts
    from dealcourier.web.routers import hunts, search_items

    seed_default_prompts()
    app = FastAPI()
    app.include_router(search_items.router, prefix="/api")
    app.include_router(hunts.router, prefix="/api")
    return TestClient(as_admin(app))


def lamps(client, *extra, **fields) -> int:
    # A source that sets `bulbs`: formulas may only name attributes seen.
    session = get_session()
    try:
        add_listing(session, None, title="seen lamp", property_details={"bulbs": 1})
    finally:
        session.close()
    return client.post("/api/search-items", json={"name": "Lamps", "preset": "item", **fields,
                                                  "metrics": list(extra)}).json()["id"]


def add(hunt_id, **kw) -> int:
    session = get_session()
    try:
        return add_listing(session, hunt_id, **{"title": "lamp", "price": 120, **kw})
    finally:
        session.close()


def test_a_formula_gate_rejects_before_the_model_is_asked(client, monkeypatch):
    hunt = lamps(client, {"name": "per_bulb", "label": "Per bulb", "formula": "price / bulbs",
                          "unit": "money", "pass": {"max": 50}})
    dear, unknown = add(hunt, property_details={"bulbs": 2}), add(hunt)
    calls = fake_model(monkeypatch)
    pipeline.run_now(hunt, dear)
    item = load_item(hunt, dear)
    assert item.state == "rejected" and item.reject_reason == "Per bulb 60 above 50" and item.per_bulb == 60
    assert calls == []
    # Unknown passes: the model is asked.
    with pytest.raises(AssertionError, match="must not be asked"):
        pipeline.run_now(hunt, unknown)


def test_values_show_on_the_card_and_follow_a_changed_formula(client, monkeypatch):
    hunt = lamps(client, {"name": "per_bulb", "formula": "price / bulbs", "pin": True},
                 {"name": "brass", "type": "bool", "ask": "Is it brass?"})
    lid = add(hunt, property_details={"bulbs": 4})
    bare = add(hunt)
    fake_model(monkeypatch, extract={"is_relevant": True, "answers": {"brass": {"value": True, "reason": "says so"}}},
               judge={"estimated_value": 200, "confidence": 0.8, "ratings": {"overall": 70, "match": 60,
                                                                               "condition": 80}})
    pipeline.run_now(hunt, lid)
    detail = client.get(f"/api/hunts/{hunt}/items/{lid}").json()
    by = {m["name"]: m for m in detail["metrics"]}
    assert by["per_bulb"]["value"] == 30 and by["per_bulb"]["pin"] is True
    assert by["brass"]["value"] is True and by["brass"]["why"] == "says so"
    assert by["profit"]["value"] == 80 and by["overall"]["value"] == 70 and by["overall"]["source"] == "score"
    assert {m["name"]: m["value"] for m in client.get(f"/api/hunts/{hunt}/items/{bare}").json()["metrics"]
            }["per_bulb"] is None

    items = client.get(f"/api/hunts/{hunt}/items?show=passed&show=new&sort=per_bulb").json()
    assert "per_bulb" in items["display"] and items["rows"][0]["per_bulb"] == 30
    assert next(c for c in items["columns"] if c["name"] == "per_bulb")["label"] == "Per bulb"

    found = client.get("/api/search-items").json()[0]["metrics"]
    for m in found:
        if m["name"] == "per_bulb":
            m["formula"] = "price / bulbs / 2"
    assert "error" not in client.put(f"/api/search-items/{hunt}", json={"metrics": found}).json()
    assert load_item(hunt, lid).per_bulb == 15                       # recomputed, no model call


def test_a_removed_metric_hides_its_column(client):
    hunt = lamps(client, {"name": "per_bulb", "formula": "price / bulbs"})
    found = [m for m in client.get("/api/search-items").json()[0]["metrics"] if m["name"] != "per_bulb"]
    updated = client.put(f"/api/search-items/{hunt}", json={"metrics": found}).json()
    assert "per_bulb" not in [m["name"] for m in updated["metrics"]]
    columns = client.get(f"/api/hunts/{hunt}/items?show=new").json()["columns"]
    assert "per_bulb" not in [c["name"] for c in columns]


def test_a_bad_metric_is_refused_with_its_reason(client):
    hunt = lamps(client)
    res = client.put(f"/api/search-items/{hunt}", json={"metrics": [{"name": "x", "formula": "price +"}]}).json()
    assert "cannot read the formula" in res["error"]


def test_how_a_metric_looks_is_not_a_new_verdict(client):
    hunt = lamps(client, {"name": "per_bulb", "formula": "price / bulbs"})
    session = get_session()
    version = lambda: config.version(session.get(SearchItem, hunt))
    before = version()
    found = client.get("/api/search-items").json()[0]["metrics"]
    found[-1].update(label="Per bulb", pin=True, unit="money")
    client.put(f"/api/search-items/{hunt}", json={"metrics": found})
    session.expire_all()
    assert version() == before
    found[-1]["pass"] = {"max": 10}
    client.put(f"/api/search-items/{hunt}", json={"metrics": found})
    session.expire_all()
    assert version() != before
    session.close()


def test_the_preview_tries_a_formula_on_the_latest_listings(client):
    hunt = lamps(client)
    add(hunt, property_details={"bulbs": 3}, price=90)
    res = client.post(f"/api/hunts/{hunt}/metrics/preview", json={"formula": "price / bulbs"}).json()
    assert res["rows"][0]["value"] == 30 and "bulbs" in res["names"] and "in_areas" in res["functions"]
    assert "error" in client.post(f"/api/hunts/{hunt}/metrics/preview", json={"formula": "1 +"}).json()


# ─── The v3 fields ──────────────────────────────────────────────────

def test_the_old_threshold_fields_still_set_the_gates(client):
    hunt = client.post("/api/search-items", json={
        "name": "Lamps", "max_price": 500, "min_value_factor": 1.3, "include_auctions": False,
        "custom_filters": ["Is it a lamp?"]}).json()
    by = {m["name"]: m for m in hunt["metrics"]}
    assert by["price"]["pass"] == {"max": 500} and by["value_factor"]["pass"] == {"min": 1.3}
    assert by["buyable"]["pass"] == {"is": True} and by["filter_1"]["ask"] == "Is it a lamp?"
    assert hunt["max_price"] == 500 and hunt["include_auctions"] is False
    updated = client.put(f"/api/search-items/{hunt['id']}", json={"max_price": None, "include_auctions": True,
                                                                  "min_profit": 40}).json()
    by = {m["name"]: m for m in updated["metrics"]}
    assert by["price"]["pass"] is None and by["buyable"]["pass"] is None and by["profit"]["pass"] == {"min": 40}
    assert updated["min_profit"] == 40 and updated["max_price"] is None


def test_a_flats_bounds_are_its_metrics_and_an_unchanged_editor_echo_changes_nothing(client):
    flat = client.post("/api/search-items", json={
        "name": "Flat", "preset": "flat",
        "property_criteria": {"rooms_min": 3.5, "price_max": 3000, "exclude_temporary": True}}).json()
    by = {m["name"]: m for m in flat["metrics"]}
    assert by["rooms"]["pass"] == {"min": 3.5} and by["price"]["pass"] == {"max": 3000}
    assert by["permanent"]["pass"] == {"is": True} and by["price_per_m2"]["pin"] is True
    session = get_session()
    stored = session.get(SearchItem, flat["id"])
    assert "rooms_min" not in stored.property_criteria
    assert config.Criteria.from_item(stored).price_max == 3000     # what the searches read
    session.close()
    # The editor sends the criteria back whole, bounds included.
    echoed = client.put(f"/api/search-items/{flat['id']}", json={"property_criteria": flat["property_criteria"]})
    assert echoed.json()["metrics"] == flat["metrics"]
    changed = client.put(f"/api/search-items/{flat['id']}",
                         json={"property_criteria": {**flat["property_criteria"], "rooms_min": 4}}).json()
    assert {m["name"]: m for m in changed["metrics"]}["rooms"]["pass"] == {"min": 4}


def test_a_v3_hunt_moves_to_metrics_and_keeps_its_verdicts(db, tmp_path):
    from dealcourier.db.engine import init_db

    session = get_session()
    hunt = SearchItem(name="Lamps", max_price=500, min_value_factor=1.5, include_auctions=False,
                      config={"generators": ["terms"], "components": list(metrics.DEFAULT_STEPS), "preset": "item",
                              "markers": [{"name": "brass", "type": "yes/no", "question": "Brass?",
                                           "require": True}],
                              "ratings": [{"name": "style", "question": "style", "weight": 2}]})
    session.add(hunt)
    session.commit()
    hunt_id, legacy = hunt.id, metrics.of(hunt)
    session.close()
    init_db(str(tmp_path / "test.db"))        # the same database, started again
    session = get_session()
    moved = session.get(SearchItem, hunt_id)
    assert metrics.of(moved) == legacy and "markers" not in moved.config
    assert moved.config["pre_metrics"]["markers"][0]["name"] == "brass"
    assert config.weights(moved) == {"overall": 1.0, "style": 2.0}
    assert [m["name"] for m in config.markers(moved)] == ["brass"]
    session.close()

    expensive = v1_listing(price=900)
    from dealcourier.pipeline.rules import Rules
    Rules("rules", set()).run(expensive, SimpleNamespace(hunt=moved))
    assert expensive.reject_reason == "Price 900 above 500"
