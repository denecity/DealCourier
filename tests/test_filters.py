"""Per-search-item prefilters: auctions, free items, price bounds."""

from datetime import timedelta

import pytest

from dealcourier.ai.evaluator import _prefilter_hard
from dealcourier.db.models import Listing, SearchItem
from dealcourier.timeutil import utc_now


def item(**kw):
    defaults = dict(name="x", include_auctions=True, include_free=False,
                    min_price=None, max_price=None)
    return SearchItem(**{**defaults, **kw})


def listing(**kw):
    defaults = dict(platform="ricardo", platform_id="1", title="t", price=100,
                    url="u", auction_end_at=None, has_buy_now=True)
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
