"""decide: rank, calibrated threshold, percentile and rarity, Re-judge all."""

import random
from datetime import datetime, timedelta
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

import conftest
from dealcourier import pipeline
from dealcourier.db import hunts
from dealcourier.db.engine import get_session
from dealcourier.db.models import Judgement, SearchItem
from dealcourier.pipeline import decide
from dealcourier.timeutil import utc_now

NOW = datetime(2026, 10, 11, 12, 0)


def make_hunt(**config) -> int:
    session = get_session()
    hunt = SearchItem(name="Lamps", config=config or None)
    session.add(hunt)
    session.commit()
    hunt_id = hunt.id
    session.close()
    return hunt_id


def add_ranked(hunt_id, rank, at, passed=False) -> int:
    session = get_session()
    lid = conftest.add_listing(session, hunt_id, title="lamp", price=10, score=rank,
                               passed_filters=passed, scraped_at=at)
    hunts.set_values(session, hunt_id, lid, rank=rank)
    session.commit()
    session.close()
    return lid


def test_rank_is_the_weighted_mean_of_the_ratings_given():
    item = SimpleNamespace(rating_overall=80, rating_match=60, rating_condition=None)
    assert decide.rank(item, {"overall": 1, "match": 1, "condition": 1}) == 70
    assert decide.rank(item, {"overall": 3, "match": 1, "condition": 1}) == 75
    assert decide.rank(SimpleNamespace(rating_overall=None), {"overall": 1}) is None


def test_the_threshold_sits_between_the_last_pass_and_the_first_miss():
    ranks = list(range(100, 80, -1))     # 20 listings over 2 days
    assert decide.calibrated(ranks, 2, 3) == 94.5      # 6 pass
    assert decide.calibrated(ranks, 2, 50) == 81       # more wanted than there are: all
    assert decide.calibrated(ranks[:5], 2, 3) is None  # too few to calibrate from


def test_three_a_day_gives_two_to_four_a_day_over_a_replayed_week(db):
    hunt_id = make_hunt(decide={"target_per_day": 3})
    rng = random.Random(8)
    for day in range(28):
        for _ in range(rng.randint(6, 16)):
            at = NOW - timedelta(days=28 - day, hours=rng.uniform(-11, 11))
            add_ranked(hunt_id, round(rng.gauss(60, 12), 1), at)
    session = get_session()
    found = decide.preview(session, session.get(SearchItem, hunt_id), 3, 7, now=NOW)
    session.close()
    assert len(found["days"]) == 7 and all(d["threshold"] for d in found["days"])
    assert 2 <= found["mean_passes"] <= 4
    assert found["threshold"] > 60


def test_decide_passes_on_the_calibrated_rank_and_places_the_find(db, monkeypatch):
    from dealcourier.ai.prompts import seed_default_prompts

    seed_default_prompts()
    hunt_id = make_hunt(decide={"target_per_day": 1, "min_rank": 99})
    for i in range(40):    # 40 over 10 days; the first day's 4 are the market's stock
        add_ranked(hunt_id, 40 + i, utc_now() - timedelta(days=10 - i / 4))
    session = get_session()
    hunt = session.get(SearchItem, hunt_id)
    assert decide.threshold(hunt) == 99       # the minimum until calibrated
    saved = decide.calibrate(session, hunt)
    assert saved["threshold"] == 70.5 and decide.threshold(hunt) == 70.5   # one a day: the top 9
    version = pipeline.config.version(hunt)
    session.close()
    session = get_session()
    assert pipeline.config.version(session.get(SearchItem, hunt_id)) == version  # not a settings change
    good = conftest.add_listing(session, hunt_id, title="lamp", price=10)
    poor = conftest.add_listing(session, hunt_id, title="lamp", price=10)
    session.close()
    for lid, rating in ((good, 76), (poor, 50)):
        conftest.fake_model(monkeypatch, extract={"is_relevant": True},
                            judge={"estimated_value": 30, "ratings": {"overall": 64, "match": rating,
                                                                      "condition": rating}})
        pipeline.run_now(hunt_id, lid)
    good, poor = conftest.load_item(hunt_id, good), conftest.load_item(hunt_id, poor)
    assert good.state == "passed" and good.rank == 72
    # 29 of the 36 rank at or below it; it and 8 others at or above, in 9 days.
    assert good.percentile == 80.6 and good.rarity_days == 1.0
    assert poor.state == "failed" and poor.reject_reason == "rank 54.7 below 70.5"


def test_rejudge_all_judges_again_without_alerting_again(db, monkeypatch):
    from dealcourier.ai.prompts import seed_default_prompts
    from dealcourier.notifications import push

    seed_default_prompts()
    hunt_id = make_hunt()
    session = get_session()
    lid = conftest.add_listing(session, hunt_id, title="lamp", price=10)
    session.close()
    sent = []
    monkeypatch.setattr(push, "send_listing_notification", lambda item: sent.append(item.id) or True)
    conftest.fake_model(monkeypatch, extract={"is_relevant": True},
                        judge={"estimated_value": 30, "ratings": {"overall": 70}})
    pipeline.run_now(hunt_id, lid)
    assert sent == [lid]

    hunts_seen = []
    monkeypatch.setattr(pipeline, "submit", lambda pairs: hunts_seen.extend(pairs))
    app = FastAPI()
    from dealcourier.web.routers import search_items

    app.include_router(search_items.router, prefix="/api")
    client = TestClient(conftest.as_admin(app))
    assert client.post(f"/api/search-items/{hunt_id}/rejudge").json() == {"status": "queued", "count": 1}
    assert hunts_seen == [(hunt_id, lid)] and conftest.load_item(hunt_id, lid).state == "new"
    session = get_session()
    hunts.set_values(session, hunt_id, lid, notified_at=None)   # even a pass never alerted
    session.commit()
    session.close()
    pipeline.run_now(hunt_id, lid)
    assert conftest.load_item(hunt_id, lid).state == "passed" and sent == [lid]
    session = get_session()
    assert len(session.scalars(select(Judgement)).all()) == 2   # the first is kept
    session.close()
    assert (hunt_id, lid) not in pipeline.quiet


def test_calibration_preview_and_target_over_the_api(db):
    hunt_id = make_hunt()
    for i in range(20):
        add_ranked(hunt_id, 50 + i, utc_now() - timedelta(days=5 - i / 4))
    app = FastAPI()
    from dealcourier.web.routers import search_items

    app.include_router(search_items.router, prefix="/api")
    client = TestClient(conftest.as_admin(app))
    assert client.get(f"/api/search-items/{hunt_id}/calibration").json() == {"error": "No target"}
    preview = client.get(f"/api/search-items/{hunt_id}/calibration?target=2&days=3").json()
    assert preview["ranked"] == 16 and len(preview["days"]) == 3   # not the first day's 4
    saved = client.put(f"/api/search-items/{hunt_id}", json={"decide": {"target_per_day": 2}}).json()
    assert saved["decide"]["target_per_day"] == 2 and saved["threshold"] == saved["calibration"]["threshold"]
    assert saved["calibration"]["ranked"] == 16
