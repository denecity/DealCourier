"""A goods hunt's gates (pipeline rules): auctions, free items, price bounds,
distance."""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from sqlalchemy import select

from conftest import add_listing, fake_model, load_item, v1_listing

from dealcourier.db.engine import get_session
from dealcourier.db.models import Judgement, SearchItem
from dealcourier.pipeline import presets
from dealcourier.pipeline.rules import Rules
from dealcourier.timeutil import utc_now


def item(**kw):
    defaults = dict(name="x", include_auctions=True, include_free=False,
                    min_price=None, max_price=None, max_distance_km=None)
    return SearchItem(**{**defaults, **kw})


def _prefilter_hard(listing, hunt):
    """(passed, reason) from the hunt's `rules` component."""
    Rules("rules", set()).run(listing, SimpleNamespace(hunt=hunt))
    return listing.state != "rejected", getattr(listing, "reject_reason", None)


def listing(**kw):
    defaults = dict(platform="ricardo", platform_id="1", title="t", price=100,
                    url="u", auction_end_at=None, has_buy_now=True,
                    distance_km=None, state="new")
    return v1_listing(**{**defaults, **kw})


# ─── Auctions ──────────────────────────────────────

def test_pure_auction_dropped_when_auctions_excluded():
    ok, reason = _prefilter_hard(
        listing(auction_end_at=utc_now() + timedelta(days=2), has_buy_now=False),
        item(include_auctions=False),
    )
    assert ok is False and "auction" in reason


def test_hybrid_survives_when_auctions_excluded():
    """Auction + Sofortkauf is still buyable outright, so it must be kept."""
    ok, _ = _prefilter_hard(
        listing(auction_end_at=utc_now() + timedelta(days=2), has_buy_now=True),
        item(include_auctions=False),
    )
    assert ok is True


def test_plain_listing_survives_when_auctions_excluded():
    ok, _ = _prefilter_hard(listing(), item(include_auctions=False))
    assert ok is True


def test_pure_auction_kept_when_auctions_included():
    ok, _ = _prefilter_hard(
        listing(auction_end_at=utc_now() + timedelta(days=2), has_buy_now=False),
        item(include_auctions=True),
    )
    assert ok is True


# ─── Free items ──────────────────────────────────────

@pytest.mark.parametrize("price", [0, -1])
def test_free_dropped_by_default(price):
    ok, reason = _prefilter_hard(listing(price=price), item())
    assert ok is False and "free" in reason


def test_free_kept_when_included():
    ok, _ = _prefilter_hard(listing(price=0), item(include_free=True))
    assert ok is True


# ─── Price bounds ──────────────────────────────────────

def test_below_min_price_dropped():
    ok, reason = _prefilter_hard(listing(price=10), item(min_price=50))
    assert ok is False and reason == "Price 10 below 50"


def test_above_max_price_dropped():
    ok, reason = _prefilter_hard(listing(price=900), item(max_price=500))
    assert ok is False and reason == "Price 900 above 500"


def test_within_bounds_passes():
    ok, reason = _prefilter_hard(listing(price=100), item(min_price=50, max_price=500))
    assert ok is True and reason is None


# ─── The verdict is the hunt's ─────────────────────────────────────────────

def test_a_listing_with_a_search_item_keeps_its_verdict(db, search_item, monkeypatch):
    from dealcourier import pipeline
    from dealcourier.ai.prompts import seed_default_prompts
    from dealcourier.db.engine import get_session

    seed_default_prompts()
    fake_model(monkeypatch, extract={"is_relevant": True, "relevance_reason": "GPU"},
               judge={"estimated_value": 500, "confidence": 0.9, "ratings": {"overall": 70}})
    session = get_session()
    lid = add_listing(session, search_item, title="RTX 4060", price=250)
    session.close()
    pipeline.run_now(search_item, lid)
    kept = load_item(search_item, lid)
    assert kept.is_relevant is True and kept.state != "new"
    assert kept.relevance_reason == "GPU" and kept.estimated_value == 500
    assert kept.state == "passed" and kept.value_factor == 2.0


def test_goods_thresholds_and_questions(db, monkeypatch):
    """Profit, value factor and every filter question gate the verdict; a
    question answered no stops before the judge is paid for."""
    from dealcourier import pipeline
    from dealcourier.ai.prompts import seed_default_prompts
    from dealcourier.db.engine import get_session

    seed_default_prompts()
    session = get_session()
    hunt = item(min_profit=100, min_value_factor=1.5, config={
        **presets.preset("item")[1]["config"], "markers": presets.filter_markers([], ["Is it working?"], False)})
    session.add(hunt)
    session.commit()
    hunt_id = hunt.id
    ok, broken, thin = (add_listing(session, hunt_id, title=t, price=200) for t in "abc")
    session.close()

    def verdict(lid, working, value):
        calls = fake_model(monkeypatch, judge={"estimated_value": value, "confidence": 0.8},
                           extract={"is_relevant": True,
                                    "answers": {"filter_1": {"value": working, "reason": "says so"}}})
        pipeline.run_now(hunt_id, lid)
        return load_item(hunt_id, lid), [c[0] for c in calls]

    passed, calls = verdict(ok, True, 400)
    assert passed.state == "passed" and calls == ["extract", "judge"]
    assert passed.filter_results["filter_1"] == {"question": "Is it working?", "passed": True,
                                                 "reason": "says so"}
    failed, calls = verdict(broken, False, 400)
    assert failed.state == "failed" and failed.reject_reason == "no: Is it working?"
    assert calls == ["extract"]
    low, _ = verdict(thin, True, 250)
    assert low.state == "failed" and low.reject_reason == "Discount 50 below 100"


def test_a_listing_the_judge_sees_no_value_in_fails(db, monkeypatch):
    """0 is the judge's answer, not a missing one (an empty listing once
    passed every gate on it)."""
    from dealcourier import pipeline
    from dealcourier.ai.prompts import seed_default_prompts
    from dealcourier.db.engine import get_session

    seed_default_prompts()
    session = get_session()
    hunt = item(min_value_factor=1.0)
    session.add(hunt)
    session.commit()
    hunt_id = hunt.id
    lid = add_listing(session, hunt_id, title="", price=225)
    session.close()
    fake_model(monkeypatch, extract={"is_relevant": False},
               judge={"estimated_value": 0, "confidence": 0, "ratings": {"overall": 0}})
    pipeline.run_now(hunt_id, lid)
    assert load_item(hunt_id, lid).reject_reason == "Value factor 0.00× below 1.00×"


def test_an_unreachable_model_leaves_the_listing_new(db, search_item, monkeypatch):
    from dealcourier import pipeline
    from dealcourier.ai.prompts import seed_default_prompts
    from dealcourier.db.engine import get_session
    from dealcourier.pipeline import ai

    seed_default_prompts()
    monkeypatch.setattr(ai, "single_message", lambda **kw: None)
    session = get_session()
    lid = add_listing(session, search_item, title="x", price=50)
    session.close()
    pipeline.run_now(search_item, lid)
    assert load_item(search_item, lid).state == "new"
    assert get_session().scalars(select(Judgement)).all() == []


# ─── Max distance: a pass requirement, not a preference ──────────────────

def test_listings_beyond_the_radius_are_rejected():
    """For anything heavy a listing three cantons away is not a deal at any
    price, so this gates passing rather than just notification."""
    hunt = item(max_distance_km=50)
    assert _prefilter_hard(listing(distance_km=12.0), hunt)[0] is True
    assert _prefilter_hard(listing(distance_km=50.0), hunt)[0] is True

    ok, reason = _prefilter_hard(listing(distance_km=180.0), hunt)
    assert ok is False and reason == "Distance 180 km above 50 km"


def test_an_unknown_distance_does_not_qualify():
    """Strict about unknowns, like every other bound: you asked for "within
    50km" and an unresolvable location is not known to qualify. Costs almost
    nothing -- distance resolves for 99.9% of real listings."""
    ok, reason = _prefilter_hard(listing(distance_km=None), item(max_distance_km=50))
    assert ok is False and "unknown" in reason


def test_no_radius_means_no_distance_check():
    """Most hunts are for things that ship. Both unset and 0 mean no limit."""
    for hunt in (item(), item(max_distance_km=0)):
        assert _prefilter_hard(listing(distance_km=900.0), hunt)[0] is True
        assert _prefilter_hard(listing(distance_km=None), hunt)[0] is True


def test_the_radius_is_checked_before_the_model_is_called(db, monkeypatch):
    """The whole point of making it a gate: distance is known before any
    model call, and on a real hunt 54% of listings are beyond 100km. Paying
    to evaluate those is the single largest avoidable cost."""
    from dealcourier import pipeline
    from dealcourier.db.engine import get_session

    fake_model(monkeypatch)
    session = get_session()
    hunt = item(max_distance_km=50)
    session.add(hunt)
    session.commit()
    lid = add_listing(session, hunt.id, price=100, distance_km=180.0)
    hunt_id = hunt.id
    session.close()
    pipeline.run_now(hunt_id, lid)
    assert load_item(hunt_id, lid).reject_reason == "Distance 180 km above 50 km"
