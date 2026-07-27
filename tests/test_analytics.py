"""Per-search-item analytics.

The invariants here are the ones that make the numbers trustworthy. The funnel
already went wrong once on real data: counting "passed" and "relevant"
independently produced 74 passed out of 50 relevant — a 148% pass rate and a
funnel that widened as it went down — because listings evaluated before
`is_relevant` existed still carry a pass/fail verdict but no relevance verdict.
"""

import pytest
from sqlalchemy import select

from dealcourier.db.engine import get_session
from dealcourier.db.models import Listing, ScrapeRun, SearchItem, SearchTermStat
from dealcourier.timeutil import utc_now
from dealcourier.web.routers.analytics import analytics, _histogram, _median, _rate


def add_listing(session, item_id, **kw):
    defaults = dict(
        platform="tutti", platform_id=f"p{session.query(Listing).count()}",
        title="thing", price=100, url="https://x.test/1",
        search_item_id=item_id, evaluated=True,
    )
    session.add(Listing(**{**defaults, **kw}))


@pytest.fixture()
def hunt(db):
    session = get_session()
    try:
        item = SearchItem(name="Test Hunt", platforms=["tutti", "ricardo"],
                          cached_search_terms=["a", "b", "c"],
                          created_at=utc_now(), updated_at=utc_now())
        session.add(item)
        session.commit()
        return item.id
    finally:
        session.close()


# ─── Helpers ──────────────────────────────────────────────────────────────

def test_a_rate_with_no_denominator_is_none_not_zero():
    """0% and "nothing measured yet" mean opposite things. Rendering both as
    0% is how a cold start gets mistaken for a broken hunt."""
    assert _rate(0, 0) is None
    assert _rate(0, 10) == 0.0
    assert _rate(3, 4) == 0.75


def test_median_handles_both_parities():
    assert _median([]) is None
    assert _median([5.0]) == 5.0
    assert _median([1.0, 2.0, 3.0]) == 2.0
    assert _median([1.0, 2.0, 3.0, 4.0]) == 2.5


def test_the_last_histogram_bucket_is_open_ended():
    """An outlier 40x value factor has to land somewhere visible instead of
    stretching every other bar flat."""
    buckets = _histogram([0.1, 1.2, 40.0], [0, 1, 2])
    assert [b["label"] for b in buckets] == ["0–1", "1–2", "2+"]
    assert [b["count"] for b in buckets] == [1, 1, 1]


def test_histogram_buckets_are_half_open():
    """A value exactly on a boundary must land in exactly one bucket."""
    buckets = _histogram([1.0], [0, 1, 2])
    assert [b["count"] for b in buckets] == [0, 1, 0]


# ─── Funnel invariants ────────────────────────────────────────────────────

def test_the_funnel_never_widens(hunt):
    """Each stage must be a subset of the one above. This is the exact shape
    that broke on real data."""
    session = get_session()
    try:
        # Passed but never relevance-judged: evaluated before the field existed.
        for _ in range(24):
            add_listing(session, hunt, passed_filters=True, is_relevant=None)
        # Properly judged: relevant, of which some passed.
        for _ in range(10):
            add_listing(session, hunt, is_relevant=True, passed_filters=True,
                        notified=True)
        for _ in range(40):
            add_listing(session, hunt, is_relevant=True, passed_filters=False)
        for _ in range(30):
            add_listing(session, hunt, is_relevant=False, passed_filters=False)
        session.commit()
    finally:
        session.close()

    data = analytics(hunt)
    values = [step["value"] for step in data["funnel"]]
    assert values == sorted(values, reverse=True), data["funnel"]
    assert data["rates"]["pass_of_relevant"] <= 1.0


def test_pass_rate_is_measured_only_over_judged_listings(hunt):
    """The 148% bug: 74 passed / 50 relevant, because most of those 74 were
    never relevance-judged at all."""
    session = get_session()
    try:
        for _ in range(24):      # passed, unjudged
            add_listing(session, hunt, passed_filters=True, is_relevant=None)
        for _ in range(10):      # judged relevant, passed
            add_listing(session, hunt, is_relevant=True, passed_filters=True)
        for _ in range(40):      # judged relevant, filtered out
            add_listing(session, hunt, is_relevant=True, passed_filters=False)
        session.commit()
    finally:
        session.close()

    data = analytics(hunt)
    assert data["totals"]["passed"] == 34          # the raw count is still shown
    assert data["totals"]["relevant"] == 50
    assert data["totals"]["relevant_and_passed"] == 10
    assert data["rates"]["pass_of_relevant"] == 0.2


def test_unjudged_listings_are_surfaced_not_hidden(hunt):
    """They make every rate read low, so the UI has to be able to say so."""
    session = get_session()
    try:
        for _ in range(7):
            add_listing(session, hunt, is_relevant=None,
                        eval_reasoning="Estimated at 300 CHF")
        for _ in range(3):
            add_listing(session, hunt, is_relevant=True)
        for _ in range(5):
            add_listing(session, hunt, is_relevant=None,
                        eval_reasoning="Prefiltered: price above max")
        session.commit()
    finally:
        session.close()

    totals = analytics(hunt)["totals"]
    assert totals["prefiltered"] == 5
    assert totals["judged"] == 3
    assert totals["unjudged"] == 7      # reached the model, no verdict recorded


# ─── Relevance denominator ────────────────────────────────────────────────

def test_relevance_rate_excludes_prefiltered_listings(hunt):
    """Prefiltered listings were rejected on price without the model ever
    seeing them. Counting them against relevance would make any hunt with tight
    price bounds look like its search terms are broken."""
    session = get_session()
    try:
        for _ in range(90):
            add_listing(session, hunt, is_relevant=None,
                        eval_reasoning="Prefiltered: price 5000 above max_price")
        for _ in range(5):
            add_listing(session, hunt, is_relevant=True)
        for _ in range(5):
            add_listing(session, hunt, is_relevant=False)
        session.commit()
    finally:
        session.close()

    data = analytics(hunt)
    assert data["rates"]["relevance"] == 0.5       # 5 of 10 judged, not 5 of 100
    assert data["rates"]["prefiltered_share"] == 0.9


# ─── Scoping ──────────────────────────────────────────────────────────────

def test_another_hunts_listings_are_never_counted(hunt):
    """Every rate here is only interpretable per hunt; bleed-through would make
    a narrow hunt look broad."""
    session = get_session()
    try:
        other = SearchItem(name="Other", created_at=utc_now(), updated_at=utc_now())
        session.add(other)
        session.commit()
        for _ in range(50):
            add_listing(session, other.id, is_relevant=True, passed_filters=True)
        add_listing(session, hunt, is_relevant=True)
        session.commit()
    finally:
        session.close()

    assert analytics(hunt)["totals"]["listings"] == 1


def test_a_missing_search_item_is_reported(db):
    assert "error" in analytics(999)


def test_an_empty_hunt_reports_nothing_rather_than_zeroes(hunt):
    data = analytics(hunt)
    assert data["totals"]["listings"] == 0
    assert data["rates"]["relevance"] is None
    assert data["quality"]["median_confidence"] is None
    assert data["runs"] == []


# ─── Runs and platforms ───────────────────────────────────────────────────

def test_runs_are_returned_oldest_first(hunt):
    """The charts read left to right, so reversing this silently mirrors every
    time series."""
    session = get_session()
    try:
        base = utc_now()
        for i in range(5):
            session.add(ScrapeRun(
                search_item_id=hunt, status="completed",
                started_at=base.replace(microsecond=i * 1000),
                finished_at=base.replace(microsecond=i * 1000 + 500),
                listings_found=100 - i, listings_new=i,
            ))
        session.commit()
    finally:
        session.close()

    runs = analytics(hunt)["runs"]
    assert [r["new"] for r in runs] == [0, 1, 2, 3, 4]
    assert runs[0]["new_rate"] == 0.0


def test_platform_hit_rate_discounts_prefiltered(hunt):
    session = get_session()
    try:
        for _ in range(8):
            add_listing(session, hunt, platform="ricardo", is_relevant=None,
                        eval_reasoning="Prefiltered: too expensive")
        add_listing(session, hunt, platform="ricardo", is_relevant=True)
        add_listing(session, hunt, platform="ricardo", is_relevant=False)
        session.commit()
    finally:
        session.close()

    ricardo = next(p for p in analytics(hunt)["platforms"] if p["platform"] == "ricardo")
    assert ricardo["listings"] == 10
    assert ricardo["prefiltered"] == 8
    assert ricardo["relevance_rate"] == 0.5        # 1 of the 2 actually judged


# ─── Terms ────────────────────────────────────────────────────────────────

def test_only_proven_terms_are_ranked(hunt):
    """An unproven term carries the optimistic placeholder score, so listing it
    among the "best" would be presenting a default as a measurement."""
    session = get_session()
    try:
        session.add(SearchTermStat(
            search_item_id=hunt, platform="tutti", term="proven",
            observations=10, decayed_relevant=5.0, decayed_runs=10.0,
            created_at=utc_now()))
        session.add(SearchTermStat(
            search_item_id=hunt, platform="tutti", term="untested",
            observations=1, decayed_relevant=0.0, decayed_runs=1.0,
            created_at=utc_now()))
        session.commit()
    finally:
        session.close()

    terms = analytics(hunt)["terms"]
    assert terms["tracked"] == 2
    assert terms["proven"] == 1
    assert [t["term"] for t in terms["best"]] == ["proven"]
    assert terms["pool"] == 3          # from cached_search_terms


def test_the_scoring_threshold_is_reported_not_hardcoded_in_the_ui():
    """The panel explains "queried at least N times" to the user. Sending N
    keeps that copy from going stale if the threshold is ever retuned."""
    from dealcourier.scheduler import term_scoring
    session = get_session()
    try:
        item = SearchItem(name="x", created_at=utc_now(), updated_at=utc_now())
        session.add(item)
        session.commit()
        assert analytics(item.id)["terms"]["min_runs"] == term_scoring.MIN_OBSERVATIONS
    finally:
        session.close()


def test_tracked_terms_count_term_platform_pairs(hunt):
    """The same term on two marketplaces is two tracked entries against one
    pool entry -- which is why "98 tracked, 61 in the pool" is not a bug."""
    session = get_session()
    try:
        for platform in ("tutti", "ricardo"):
            session.add(SearchTermStat(
                search_item_id=hunt, platform=platform, term="same term",
                observations=5, decayed_relevant=1.0, decayed_runs=5.0,
                created_at=utc_now()))
        session.commit()
    finally:
        session.close()

    terms = analytics(hunt)["terms"]
    assert terms["tracked"] == 2
    assert terms["pool"] == 3


# ─── Per-run platform stats ───────────────────────────────────────────────

def test_platform_rows_are_recorded_for_a_run(hunt):
    """ScrapeRun's counters are sums across marketplaces, which hides the thing
    worth seeing: 400 listings reads very differently if 390 came from one
    marketplace at a 0.1% hit rate."""
    from dealcourier.db.models import ScrapeRunPlatform
    from dealcourier.scheduler.runner import PlatformResult, _record_platform_stats

    session = get_session()
    try:
        run = ScrapeRun(search_item_id=hunt, status="running", started_at=utc_now())
        session.add(run)
        session.commit()

        ids = []
        for i, (relevant, passed) in enumerate([(True, True), (True, False), (False, False)]):
            listing = Listing(
                platform="tutti", platform_id=f"t{i}", title="x", price=1,
                url="u", search_item_id=hunt, evaluated=True,
                is_relevant=relevant, passed_filters=passed)
            session.add(listing)
            session.flush()
            ids.append(listing.id)
        session.commit()

        _record_platform_stats(session, run, [
            PlatformResult(platform="tutti", found=30, new_ids=ids,
                           terms_queried=61, terms_available=61, seconds=120.0),
            PlatformResult(platform="ricardo", found=5, new_ids=[],
                           terms_queried=37, terms_available=61, seconds=1100.0,
                           error="rate limited"),
        ])

        rows = {r.platform: r for r in session.execute(
            select(ScrapeRunPlatform)).scalars()}
    finally:
        session.close()

    assert rows["tutti"].listings_new == 3
    assert rows["tutti"].listings_relevant == 2
    assert rows["tutti"].listings_passed == 1
    assert rows["tutti"].terms_queried == 61
    assert rows["ricardo"].listings_new == 0
    assert rows["ricardo"].terms_queried == 37      # budget-limited, not the pool
    assert rows["ricardo"].error_message == "rate limited"
