"""The scriptable metric system (docs/mcp-analytics-spec.md): the registry,
save-time validation, per-anchor travel functions, versions, stats,
evaluations, simulation, labels and term stats -- and the end-to-end use
case: commute minutes pinned on a flat hunt from a fresh chat."""

import json
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from conftest import add_listing
from dealcourier import analytics, mcp_server
from dealcourier.db.engine import get_session
from dealcourier.db.models import Judgement
from dealcourier.pipeline import config, metrics, registry, validation
from dealcourier.pipeline.config import Anchor, Criteria
from dealcourier.timeutil import utc_now
from dealcourier.web.routers.search_items import SearchItemCreate, create_search_item

ETH, HB, SIHL = (47.40863, 8.50792), (47.3784, 8.5404), (47.36006, 8.52303)


# ─── Registry and formulas ─────────────────────────────────────────

def test_every_registry_entry_has_a_doc_and_an_example():
    for e in registry.entries():
        assert e.doc and e.example, e.name
        if e.kind == "function":
            assert e.impl is not None and e.name in metrics.FUNCTIONS
    assert set(metrics.FUNCTIONS) == {e.name for e in registry.FUNCTIONS}


def test_the_location_report_writes_only_registered_keys():
    """The fixture is the real Swiss report (tests/test_geo builds it); a key
    a component starts writing must be registered before formulas use it."""
    reports = json.loads((Path(__file__).parent / "fixtures/geo/ch_reports.json").read_text(encoding="utf-8"))
    declared = registry.REPORT_WRITERS["location_report"] | registry.REPORT_WRITERS["travel"]
    for case in reports:
        assert set(case["report"]) <= declared, set(case["report"]) - declared
        for trip in case["report"].get("commutes") or []:
            assert "minutes" in trip


def env_with(*anchors):
    return metrics.Env(Criteria(anchors=[Anchor(label=l, lat=a, lon=b, max_minutes=m, place_id=p, weight=w)
                                         for p, l, (a, b), m, w in anchors]))


TRIPS = {"commutes": [
    {"label": "ETH Hönggerberg", "place_id": 2, "anchor": list(ETH), "max_minutes": 40, "minutes": 31,
     "transfers": 1, "walk_minutes": 7, "mode": "transit"},
    {"label": "Zürich HB", "anchor": list(HB), "max_minutes": 40, "minutes": 6, "mode": "walk"},
]}


def test_travel_functions_read_one_anchor_by_id_or_label():
    env = env_with((2, "ETH Hönggerberg", ETH, 40, 1.0), (3, "Zürich HB", HB, 40, 3.0), (4, "Sihlcity", SIHL, 20, 1.0))
    flat = SimpleNamespace(geo_report=TRIPS, lat=47.39, lon=8.51)
    calc = lambda f: metrics.evaluate(f, flat, env)
    assert calc("travel_minutes(2)") == 31 and calc('travel_minutes("ETH Hönggerberg")') == 31
    assert calc("travel_minutes(3)") == 6        # matched by coordinates: an older report has no place_id
    assert calc("travel_minutes(4)") is None     # routing failed: null, never 0
    assert calc("travel_transfers(2)") == 1 and calc("travel_transfers(3)") == 0
    assert calc("walk_minutes(2)") == 7 and calc("walk_minutes(3)") == 6
    assert calc("commute_ok(2)") is True and calc("commute_ok(4)") is None
    assert calc("commute_weighted()") == round((31 + 3 * 6) / 4, 1)
    assert 0 < calc("distance_to(3)") < 3


def test_a_formula_can_name_another_metric_and_a_score():
    found = [metrics.normalize(m) for m in (
        {"name": "ppm", "formula": "price / living_area_m2"},
        {"name": "cheap", "type": "bool", "formula": "ppm < 30"},
        {"name": "overall", "type": "score", "ask": "overall"})]
    env = metrics.Env(None, found)
    item = SimpleNamespace(price=2400, living_area_m2=100, rating_overall=55)
    assert metrics.evaluate("cheap and overall >= 50", item, env) is True


# ─── Save-time validation ─────────────────────────────────────────

def scope(**kw):
    return validation.Scope(**{"preset": "flat", "components": ["geocode", "rules", "location_report", "travel",
                                                                 "location_rules", "ai_judge", "decide"], **kw})


def audit(*raw, **kw):
    return validation.audit(metrics.validate(list(raw)), scope(**kw))


def test_an_unknown_report_key_is_rejected_with_the_valid_keys():
    errors, _ = audit({"name": "probe", "formula": 'report("zzz_probe")'})
    assert len(errors) == 1 and "zzz_probe" in errors[0] and "road_noise_db" in errors[0]
    assert '"formula": "report(\\"' in errors[0] or "Example" in errors[0]


def test_an_unknown_anchor_is_rejected_with_the_hunts_anchors():
    anchors = [Anchor("ETH Hönggerberg", *ETH, place_id=2), Anchor("Zürich HB", *HB, place_id=3)]
    errors, _ = audit({"name": "c", "formula": 'travel_minutes("Nowhere")'}, anchors=anchors)
    assert "Nowhere" in errors[0] and '2 = "ETH Hönggerberg"' in errors[0] and "3 =" in errors[0]
    errors, _ = audit({"name": "c", "formula": "travel_minutes(9)"}, anchors=anchors)
    assert "no anchor 9" in errors[0]
    errors, _ = audit({"name": "c", "formula": 'travel_minutes(2, "bike")'}, anchors=anchors)
    assert "transit" in errors[0]
    assert audit({"name": "c", "formula": "travel_minutes(2)"}, anchors=anchors) == ([], [])


def test_unknown_names_cycles_and_missing_components_are_rejected():
    errors, _ = audit({"name": "a", "formula": "pirce / 2"})
    assert "unknown name 'pirce'" in errors[0] and "price" in errors[0]
    errors, _ = audit({"name": "a", "formula": "b + 1"}, {"name": "b", "formula": "a * 2"})
    assert any("circle" in e for e in errors)
    errors, _ = validation.audit(metrics.validate([{"name": "c", "formula": "commutes_ok()"}]),
                                 scope(components=["geocode", "rules", "decide"]))
    assert "travel component" in errors[0]


@pytest.mark.parametrize("raw, words", [
    ({"name": "a", "type": "bool", "formula": "price > 1", "pass": {"min": 3}}, '{"is": true}'),
    ({"name": "a", "type": "number", "formula": "price", "choices": ["x"]}, "choice"),
    ({"name": "a", "type": "number", "formula": "price", "weight": 2}, "score"),
])
def test_fields_that_do_not_fit_the_type_are_rejected_not_dropped(raw, words):
    with pytest.raises(metrics.MetricError, match="pass|choices|weight") as e:
        metrics.validate([raw])
    assert words in str(e.value)


def test_an_unchanged_stored_metric_only_warns():
    found = metrics.validate([{"name": "probe", "formula": 'report("zzz_probe")'}])
    errors, warnings = validation.audit(found, scope(), previous=found)
    assert errors == [] and "zzz_probe" in warnings[0]


# ─── The fixture hunt: a flat hunt like hunt 9 ───────────────────

def flat_hunt(rows: int = 30) -> int:
    from conftest import admin_id

    created = create_search_item(SearchItemCreate(
        name="Flat: Zürich", preset="flat", platforms=["flatfox"],
        property_criteria={"offer_type": "rent", "areas": [{"label": "West", "lat": 47.39, "lon": 8.49,
                                                            "radius_km": 3}],
                           "anchors": [{"label": "ETH Hönggerberg", "lat": ETH[0], "lon": ETH[1], "max_minutes": 40},
                                       {"label": "Zürich HB", "lat": HB[0], "lon": HB[1], "max_minutes": 40},
                                       {"label": "Sihlcity Nord", "lat": SIHL[0], "lon": SIHL[1],
                                        "max_minutes": 40}]},
        metrics=[{"name": "balcony", "type": "bool", "ask": "Does it have a private balcony?",
                  "sources": ["alert", "text", "photos"], "pass": {"is": True}}]), user_id=admin_id())
    assert "error" not in created, created
    hunt_id = created["id"]
    places = [a["place_id"] for a in created["property_criteria"]["anchors"]]
    session = get_session()
    try:
        for i in range(rows):
            # Stored verdicts as this configuration reaches them: commutes
            # (location_rules), then the balcony (marker_rules), then the
            # rank (overall, location 65, home 65; threshold 60).
            eth, balcony, overall = 20 + i % 25, i % 4 != 0, float(40 + i)
            rank = round((overall + 130) / 3, 1)
            stop = ("location_rules", "Commutes over the limit") if eth > 40 else                 ("marker_rules", "no balcony") if not balcony else                 ("decide", f"rank {rank:g} below 60") if rank < 60 else None
            passed = stop is None
            trips = [{"label": "ETH Hönggerberg", "place_id": places[0], "anchor": list(ETH), "max_minutes": 40,
                      "minutes": eth, "transfers": 1, "walk_minutes": 5, "mode": "transit"},
                     {"label": "Zürich HB", "place_id": places[1], "anchor": list(HB), "max_minutes": 40,
                      "minutes": 10 + i % 5, "transfers": 0, "walk_minutes": 4, "mode": "transit"},
                     {"label": "Sihlcity Nord", "place_id": places[2], "anchor": list(SIHL), "max_minutes": 40,
                      "minutes": 15, "transfers": 1, "walk_minutes": 6, "mode": "transit"}]
            lid = add_listing(session, hunt_id, platform="flatfox", title=f"Flat {i}", price=1500 + 10 * i,
                              latitude=47.39, longitude=8.49, geo_precision="address", rooms=2.5,
                              living_area_m2=60, passed_filters=passed,
                              geo_report={"precision": "address", "road_noise_db": 50 + i % 10, "commutes": trips},
                              rating_overall=overall, rating_location=65.0, rating_home=65.0,
                              rank=rank, balcony=balcony, rejected_by=stop and stop[0],
                              reject_reason=stop and stop[1], pipeline_version=0)
            if stop and stop[0] == "location_rules":
                hunts_set(session, hunt_id, lid, state="rejected")
            session.add(Judgement(hunt_id=hunt_id, listing_id=lid, outputs={"state": "passed" if passed else "failed"},
                                  model="m", pipeline_version=0))
        session.commit()
    finally:
        session.close()
    return hunt_id


def hunts_set(session, hunt_id, lid, **values):
    from dealcourier.db import hunts

    hunts.set_values(session, hunt_id, lid, **values)


def anchors_of(hunt_id):
    return mcp_server.describe_metric_system(hunt_id=hunt_id)["hunt"]["anchors"]


def commute_metrics(anchors):
    by = {a["label"]: a["place_id"] for a in anchors}
    return [{"name": n, "label": l, "type": "number", "formula": f"travel_minutes({by[a]})", "pin": True,
             "unit": "min", "decimals": 0, "better": "lower"}
            for n, l, a in (("commute_eth", "ETH Hönggerberg", "ETH Hönggerberg"),
                            ("commute_sihlcity", "Sihlcity Nord", "Sihlcity Nord"),
                            ("commute_hb", "Zürich HB", "Zürich HB"))]


def test_end_to_end_commute_times_from_a_fresh_chat(db):
    """describe -> simulate -> save, no guessing, no probe on the live hunt."""
    hunt_id = flat_hunt()
    described = mcp_server.describe_metric_system(hunt_id=hunt_id)
    assert "travel_minutes" in [f["name"] for f in described["functions"]]
    anchors = described["hunt"]["anchors"]
    assert [a["label"] for a in anchors] == ["ETH Hönggerberg", "Zürich HB", "Sihlcity Nord"]
    before = mcp_server.get_hunt(hunt_id)["version_id"]

    sim = mcp_server.simulate_hunt(hunt_id, {"add_metrics": commute_metrics(anchors)})
    assert sim["model_calls"] == 0 and sim["validation"]["valid"]
    for name in ("commute_eth", "commute_sihlcity", "commute_hb"):
        dist = sim["new_metrics"][name]
        assert dist["null_rate"] == 0 and dist["min"] is not None, (name, dist)
    assert sim["new_metrics"]["commute_eth"]["min"] == 20
    assert mcp_server.get_hunt(hunt_id)["version_id"] == before     # nothing saved

    saved = mcp_server.update_hunt(hunt_id, add_metrics=commute_metrics(anchors))
    assert saved["version_created"] and saved["version_id"] != before
    names = [m["name"] for m in mcp_server.get_hunt(hunt_id)["metrics"]]
    assert {"commute_eth", "commute_hb", "commute_sihlcity", "price_per_m2"} <= set(names)
    rows = mcp_server.list_evaluations(hunt_id, fields=["id", "commute_eth"], limit=5)["rows"]
    assert all(r["commute_eth"] is not None for r in rows)


def test_update_rejects_a_probe_and_validate_only_changes_nothing(db):
    hunt_id = flat_hunt(3)
    with pytest.raises(ToolError, match="zzz_probe.*road_noise_db"):
        mcp_server.update_hunt(hunt_id, add_metrics=[{"name": "probe", "formula": 'report("zzz_probe")'}])
    with pytest.raises(ToolError, match="Nowhere"):
        mcp_server.update_hunt(hunt_id, add_metrics=[{"name": "c", "formula": 'travel_minutes("Nowhere")'}])
    version = mcp_server.get_hunt(hunt_id)["version_id"]
    checked = mcp_server.update_hunt(hunt_id, add_metrics=[{"name": "ppr", "formula": "price / rooms"}],
                                     validate_only=True)
    assert checked["valid"] and "ppr" in [m["name"] for m in checked["would_be"]["metrics"]]
    assert checked["version_id"] == version
    after = mcp_server.get_hunt(hunt_id)
    assert after["version_id"] == version and "ppr" not in [m["name"] for m in after["metrics"]]


def test_every_update_is_a_version_and_revert_restores_it_exactly(db):
    from dealcourier.db import versions
    from dealcourier.db.models import SearchItem

    hunt_id = flat_hunt(2)
    first = mcp_server.get_hunt(hunt_id)
    mcp_server.update_hunt(hunt_id, eval_hint="Quiet streets only.", decide={"min_rank": 55},
                           add_metrics=[{"name": "ppr", "formula": "price / rooms", "pin": True}])
    history = mcp_server.list_hunt_versions(hunt_id)["versions"]
    assert len(history) == 2 and history[0]["changes"]["metrics"]["added"] == ["ppr"]
    reverted = mcp_server.update_hunt(hunt_id, revert_to=first["version_id"])
    assert reverted["version_created"]
    session = get_session()
    try:
        hunt = session.get(SearchItem, hunt_id)
        restored = versions.snapshot(hunt)
        original = versions.latest(session, hunt_id)
        assert restored == session.get(versions.HuntVersion, first["version_id"]).snapshot
        assert original.note == f"revert to {first['version_id']}"
    finally:
        session.close()


def test_stats_answer_the_hunt_9_questions_quickly(db):
    hunt_id = flat_hunt(30)
    started = time.monotonic()
    stats = mcp_server.get_hunt_stats(hunt_id)
    assert time.monotonic() - started < 2
    stages = [f["stage"] for f in stats["funnel"]]
    assert stages[:3] == ["scraped", "already_seen", "deduplicated"] and stages[-1] == "alerted"
    gates = {g["metric"]: g for g in stats["gates"]}
    assert gates["balcony"]["failed"] > 0                        # does the balcony gate ever fail
    assert gates["commutes_ok"]["failed"] == 4                    # how often is commutes_ok false
    assert sum(v for k, v in stats["scores"]["overall"]["histogram"].items()
               if k in ("50-54", "55-59")) == 10                 # between 50 and 60 overall
    assert stats["alerts"]["by_platform"] == {"flatfox": 12}     # which platform alerts
    assert "above_threshold_per_day" in stats["scores"]["rank"]
    by_platform = mcp_server.get_hunt_stats(hunt_id, group_by="platform")["groups"]
    assert by_platform["flatfox"]["matched"] == 30


def test_list_evaluations_filters_selects_fields_and_pages(db):
    hunt_id = flat_hunt(30)
    page = mcp_server.list_evaluations(hunt_id, where="overall >= 50 and overall < 60",
                                       fields=["id", "price", "overall", "failed_gates"], limit=4, sort="overall")
    assert page["total"] == 10 and len(page["rows"]) == 4
    assert set(page["rows"][0]) == {"id", "price", "overall", "failed_gates", "evaluation_id",
                                    "config_version", "current"}
    assert [r["overall"] for r in page["rows"]] == [59, 58, 57, 56]
    rest = mcp_server.list_evaluations(hunt_id, where="overall >= 50 and overall < 60", sort="overall",
                                       fields=["overall"], limit=4, cursor=page["next_cursor"])
    assert [r["overall"] for r in rest["rows"]] == [55, 54, 53, 52]
    with pytest.raises(ToolError, match="unknown name 'overal'"):
        mcp_server.list_evaluations(hunt_id, where="overal > 3")
    failed = mcp_server.list_evaluations(hunt_id, failed_gate="balcony", fields=["id", "balcony"], limit=100)
    assert failed["total"] > 0 and all(r["balcony"] is False for r in failed["rows"])
    one = mcp_server.get_evaluation(page["rows"][0]["evaluation_id"], include=["report", "stage_log"])
    assert one["report"]["commutes"] and one["stage_log"]["evaluations"]


def test_simulating_a_threshold_makes_no_model_calls_and_lists_flips(db, monkeypatch):
    from dealcourier.pipeline import ai

    monkeypatch.setattr(ai, "single_message", lambda **kw: pytest.fail("no model call in cheap mode"))
    hunt_id = flat_hunt(30)
    sim = mcp_server.simulate_hunt(hunt_id, {"decide": {"min_rank": 70}})
    assert sim["model_calls"] == 0
    assert sim["after"]["alerts"] < sim["before"]["alerts"]
    assert sim["flips"]["no_longer_alerting"] and not sim["flips"]["newly_alerting"]
    assert sim["flips"]["no_longer_alerting"][0]["gate"] == "rank"
    stale = mcp_server.simulate_hunt(hunt_id, {"eval_hint": "Something else"})
    assert any("ai_judge rerun required" in n for n in stale["invalidated"])


def test_labels_from_the_app_show_in_list_labels_and_precision(db):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from conftest import as_admin
    from dealcourier.web.routers import hunts

    hunt_id = flat_hunt(20)
    app = FastAPI()
    app.include_router(hunts.router, prefix="/api")
    client = TestClient(as_admin(app))
    rows = mcp_server.list_evaluations(hunt_id, fields=["id", "alerted"], limit=10)["rows"]
    alerted = [r for r in rows if r["alerted"]]
    assert client.post(f"/api/hunts/{hunt_id}/items/{alerted[0]['id']}/label", json={"label": "good"}).json()["label"] == "good"
    mcp_server.label_evaluation(alerted[1]["evaluation_id"], "bad", reason="laminate", tags=["Laminate"])
    labels = mcp_server.list_labels(hunt_id)
    assert labels["count"] == 2 and labels["precision"] == 0.5 and labels["tags"] == {"laminate": 1}
    assert "no_balcony" in labels["suggested_tags"]
    assert mcp_server.get_hunt_stats(hunt_id)["alerts"]["labels"]["precision"] == 0.5
    assert client.get(f"/api/hunts/{hunt_id}/items/{alerted[0]['id']}").json()["label"]["label"] == "good"


def test_calibration_suggests_the_rank_that_separates_labels():
    pairs = [(r, r >= 62) for r in range(40, 80)]
    found = analytics.best_threshold(pairs)
    assert 61 <= found["threshold"] <= 62 and found["accuracy"] == 1.0
    assert analytics.best_threshold(pairs[:10]) is None


def test_term_stats_per_term_and_per_area(db):
    from dealcourier.db.models import ActionLog, SearchItem

    hunt_id = mcp_server.create_hunt(name="Lamps")["created"]["id"]
    session = get_session()
    try:
        hunt = session.get(SearchItem, hunt_id)
        hunt.cached_search_terms = ["Lamps", "Artemide"]
        session.add_all([ActionLog(hunt_id=hunt_id, connector="tutti", action="text", query="Artemide",
                                   result="ok", found=12, new=3),
                         ActionLog(hunt_id=hunt_id, connector="tutti", action="text", query="Old term",
                                   result="ok", found=2, new=0)])
        session.commit()
        add_listing(session, hunt_id, title="Artemide Tolomeo", price=90, search_term="Artemide",
                    passed_filters=True)
    finally:
        session.close()
    out = mcp_server.get_term_stats(hunt_id)
    rows = {r["query"]: r for r in out["rows"]}
    assert rows["Artemide"]["alerts"] == 1 and rows["Artemide"]["hits"] == 12 and not rows["Artemide"]["retired"]
    assert rows["Old term"]["retired"] and out["totals"]["top10_alert_share"] == 1.0
    flat = mcp_server.get_term_stats(flat_hunt(3))
    assert flat["by"] == "area" and flat["rows"][0]["query"] == "West"


def test_describe_lists_everything_and_tool_descriptions_stay_short():
    import asyncio

    out = mcp_server.describe_metric_system()
    names = {e["name"] for k in ("functions", "variables", "report_keys") for e in out[k]}
    assert {e.name for e in registry.entries()} <= names
    assert {"pin", "better", "good", "bad", "if_unknown"} <= set(out["metric_schema"])
    assert {"display", "views", "decide", "calibration", "alert_guarantees", "term_tuning"} <= set(out["hunt_fields"])
    assert len(out["examples"]) == 3 and "null" in out["grammar"]
    assert mcp_server.describe_metric_system(name="travel_minutes")["example"] == "travel_minutes(2)"
    for tool in asyncio.run(mcp_server.mcp.list_tools()):
        assert len(tool.description) < 1500, tool.name


def test_full_simulation_reruns_only_the_stale_stage_and_writes_nothing(db, monkeypatch):
    from conftest import fake_model, load_item
    from dealcourier.ai.prompts import seed_default_prompts

    seed_default_prompts()
    hunt_id = flat_hunt(3)        # 0: no balcony (stops before the judge); 1, 2: rank 57 < 60
    calls = fake_model(monkeypatch, judge={"ratings": {"overall": 90, "location": 90, "home": 90},
                                           "estimated_value": 2000, "confidence": 0.8, "pros": [], "cons": [],
                                           "reasoning": "fine"})
    sim = mcp_server.simulate_hunt(hunt_id, {"eval_hint": "Light matters most."}, rerun="full")
    assert sim["model_calls"] == 2 and len(calls) == 2
    assert sim["flips"]["newly_alerting_total"] == 2 and sim["after"]["alerts"] == 2
    ids = [r["id"] for r in mcp_server.list_evaluations(hunt_id, fields=["id"])["rows"]]
    assert all(load_item(hunt_id, i).rating_overall < 50 for i in ids)      # stored outputs untouched
    assert mcp_server.get_hunt(hunt_id)["eval_hint"] is None


def test_full_simulation_asks_before_exceeding_the_budget(db, monkeypatch):
    from dealcourier import analytics as a

    monkeypatch.setattr(a, "_budget", lambda: 1)
    hunt_id = flat_hunt(3)
    sim = mcp_server.simulate_hunt(hunt_id, {"eval_hint": "x"}, rerun="full")
    assert sim["needs_confirmation"] and sim["estimated_model_calls"] > 1
