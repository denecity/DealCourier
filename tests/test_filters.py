"""Per-search-item prefilters: auctions, free items, price bounds."""

from datetime import timedelta

import pytest

from dealcourier.ai.evaluator import _prefilter_hard
from dealcourier.db.models import Listing, SearchItem
from dealcourier.timeutil import utc_now


def item(**kw):
    defaults = dict(name="x", include_auctions=True, include_free=False,
                    min_price=None, max_price=None, max_distance_km=None)
    return SearchItem(**{**defaults, **kw})


def listing(**kw):
    defaults = dict(platform="ricardo", platform_id="1", title="t", price=100,
                    url="u", auction_end_at=None, has_buy_now=True,
                    distance_km=None)
    return Listing(**{**defaults, **kw})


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
    assert ok is False and "below min_price" in reason


def test_above_max_price_dropped():
    ok, reason = _prefilter_hard(listing(price=900), item(max_price=500))
    assert ok is False and "above max_price" in reason


def test_within_bounds_passes():
    ok, reason = _prefilter_hard(listing(price=100), item(min_price=50, max_price=500))
    assert ok is True and reason is None


# ─── Relevance requires something to be relevant to ──────────────────────

def apply_result(session, listing_obj, data):
    from dealcourier.ai.evaluator import _apply_eval_result
    session.add(listing_obj)
    session.commit()
    _apply_eval_result(listing_obj, data, session)
    session.commit()
    return listing_obj


def test_orphaned_listings_get_no_relevance_verdict(db, search_item):
    """A listing whose search item was deleted renders the prompt with no
    target, so the model answers by describing the listing and says yes to
    everything -- a gaming monitor came back "relevant: gaming monitor".
    NULL already means "no verdict", so record nothing rather than noise."""
    from dealcourier.db.engine import get_session

    session = get_session()
    try:
        orphan = apply_result(
            session,
            Listing(platform="tutti", platform_id="orphan", title="Monitor",
                    price=130, url="u", search_item_id=None),
            {"is_relevant": True, "relevance_reason": "gaming monitor",
             "estimated_value": 200, "confidence": 0.9},
        )
        assert orphan.is_relevant is None
        assert orphan.relevance_reason is None
        assert orphan.evaluated is True          # the rest still applies
        assert orphan.estimated_value == 200
    finally:
        session.close()


def test_a_listing_with_a_search_item_keeps_its_verdict(db, search_item):
    from dealcourier.db.engine import get_session

    session = get_session()
    try:
        kept = apply_result(
            session,
            Listing(platform="tutti", platform_id="real", title="RTX 4060",
                    price=250, url="u", search_item_id=search_item),
            {"is_relevant": True, "relevance_reason": "GPU",
             "estimated_value": 500, "confidence": 0.9},
        )
        assert kept.is_relevant is True
        assert kept.relevance_reason == "GPU"
    finally:
        session.close()


# ─── Max distance: a pass requirement, not a preference ──────────────────

def test_listings_beyond_the_radius_are_rejected():
    """For anything heavy a listing three cantons away is not a deal at any
    price, so this gates passing rather than just notification."""
    hunt = item(max_distance_km=50)
    assert _prefilter_hard(listing(distance_km=12.0), hunt)[0] is True
    assert _prefilter_hard(listing(distance_km=50.0), hunt)[0] is True

    ok, reason = _prefilter_hard(listing(distance_km=180.0), hunt)
    assert ok is False and "beyond max_distance_km" in reason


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


def test_the_radius_is_checked_before_the_model_is_called():
    """The whole point of putting it in the prefilter: distance is known at
    scrape time, and on a real hunt 54% of listings are beyond 100km. Paying
    to evaluate those is the single largest avoidable cost."""
    import inspect

    from dealcourier.ai import evaluator
    source = inspect.getsource(evaluator._prefilter_hard)
    assert "max_distance_km" in source, \
        "distance moved out of the prefilter — it would cost a model call per listing"
