"""End-to-end scrape cycle tests.

These exist because two bugs survived indefinitely without them: the per-run
counters (listings_evaluated / passed / notifications_sent) were never assigned
at all, and listings_new double-counted across platforms. Both are asserted
explicitly below.
"""

from unittest.mock import patch

import pytest
from sqlalchemy import select

from dealcourier.db.engine import get_session
from dealcourier.db.models import Listing, ScrapeRun
from dealcourier.scrapers.base import RawListing


def fake_search_multiple(self, terms, on_term=None):
    """3 unique listings per platform, tagged with the term that 'found' them.

    Mirrors the real contract: every term reports through `on_term`, including
    the ones that find nothing, since a term going quiet is a scoring signal.
    """
    results = []
    for index, term in enumerate(terms):
        found = [
            RawListing(
                platform=self.platform,
                platform_id=f"{self.platform}-{i}",
                title=f"{self.platform} item {i}",
                price=100 + i,
                url=f"https://example.test/{self.platform}/{i}",
                postcode="8001",
                search_term=term,
            )
            for i in range(3)
        ] if index == 0 else []       # only the first term finds anything
        results.extend(found)
        if on_term is not None:
            on_term(term, found, 0.01)
    return results


def make_eval(pass_count):
    """Evaluate every listing; mark the first `pass_count` as passing."""
    budget = {"n": pass_count}

    def _eval(listing_id):
        session = get_session()
        try:
            listing = session.get(Listing, listing_id)
            listing.evaluated = True
            listing.estimated_value = 500
            listing.value_factor = 2.0
            if budget["n"] > 0:
                listing.passed_filters = True
                budget["n"] -= 1
            else:
                listing.passed_filters = False
            session.commit()
            return True
        finally:
            session.close()

    return _eval


@pytest.fixture()
def run_cycle(search_item):
    """Run one full cycle with scraping and the AI stubbed out.

    Only the webhook call itself is faked, so the real notification bookkeeping
    runs: alerts are dispatched by the evaluation workers the moment a listing
    passes, and `notifications_sent` is counted from the database afterwards
    rather than returned by any single call.
    """

    def _run(pass_count=2, backstop_calls=None):
        import dealcourier.scheduler.runner as runner
        from dealcourier.notifications import discord
        from dealcourier.scheduler import eval_queue

        real_backstop = discord.send_notifications_for_passed

        def spy(ids):
            sent = real_backstop(ids)
            if backstop_calls is not None:
                backstop_calls.append(sent)
            return sent

        eval_queue.start(2)
        with patch.object(runner.BaseScraper, "search_multiple", fake_search_multiple), \
             patch("dealcourier.scheduler.runner.get_term_pool", lambda si: ["widget"]), \
             patch("dealcourier.ai.evaluator.evaluate_listing_single", make_eval(pass_count)), \
             patch("dealcourier.notifications.discord.send_listing_notification",
                   lambda listing: True), \
             patch("dealcourier.scheduler.runner.send_notifications_for_passed", spy):
            runner.run_scrape_cycle()

        session = get_session()
        try:
            return session.execute(select(ScrapeRun)).scalars().one()
        finally:
            session.close()

    return _run


def test_run_counters_are_recorded(run_cycle):
    """Every counter must reflect this run -- they used to all stay at 0."""
    run = run_cycle(pass_count=2)
    assert run.status == "completed"
    assert run.listings_found == 6          # 3 per platform x 2 platforms
    assert run.listings_evaluated == 6
    assert run.listings_passed == 2
    assert run.notifications_sent == 2


def test_listings_new_is_not_double_counted(run_cycle):
    """2 platforms x 3 listings is 6, not 9 (was 2A+B before the fix)."""
    run = run_cycle()
    assert run.listings_new == 6


def test_second_cycle_finds_nothing_new(run_cycle):
    """Re-scraping the same listings must not re-insert them."""
    run_cycle()
    session = get_session()
    try:
        first_total = session.execute(select(Listing)).scalars().all()
    finally:
        session.close()

    import dealcourier.scheduler.runner as runner
    from dealcourier.scheduler import eval_queue

    eval_queue.start(2)
    with patch.object(runner.BaseScraper, "search_multiple", fake_search_multiple), \
         patch("dealcourier.scheduler.runner.get_term_pool", lambda si: ["widget"]), \
         patch("dealcourier.ai.evaluator.evaluate_listing_single", make_eval(0)), \
         patch("dealcourier.scheduler.runner.send_notifications_for_passed", lambda ids: 0):
        runner.run_scrape_cycle()

    session = get_session()
    try:
        runs = session.execute(select(ScrapeRun).order_by(ScrapeRun.id)).scalars().all()
        second_total = session.execute(select(Listing)).scalars().all()
    finally:
        session.close()

    assert len(second_total) == len(first_total) == 6
    assert runs[1].listings_found == 6      # still scraped them
    assert runs[1].listings_new == 0        # but inserted nothing


def test_search_term_records_the_term_not_the_platform(run_cycle):
    """search_term used to be assigned raw.platform."""
    run_cycle()
    session = get_session()
    try:
        listings = session.execute(select(Listing)).scalars().all()
    finally:
        session.close()
    assert {l.search_term for l in listings} == {"widget"}


def test_notifications_are_sent_by_the_workers_not_the_backstop(run_cycle):
    """Alerts go out the instant a listing passes evaluation, not batched at
    the end of the run. With ricardo taking 30 minutes, batching meant a deal
    evaluated in minute 1 sat unsent for 29.

    The run-level call is only a backstop, so it should find nothing left."""
    backstop = []
    run = run_cycle(pass_count=2, backstop_calls=backstop)

    assert run.notifications_sent == 2
    assert backstop == [0], f"backstop had to clean up {backstop} — workers missed some"

    session = get_session()
    try:
        listings = session.execute(select(Listing)).scalars().all()
    finally:
        session.close()
    notified = {l.id for l in listings if l.notified}
    passed = {l.id for l in listings if l.passed_filters}
    assert notified == passed
    assert all(l.notified_at is not None for l in listings if l.notified)
