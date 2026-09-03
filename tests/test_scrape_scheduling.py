"""Term budgeting, per-term queueing and parallel platform scraping.

These cover the scheduling half of the pipeline: how many terms a platform gets
per run, when their results reach the evaluation queue, and whether platforms
actually overlap. The scoring maths itself lives in test_term_scoring.py.
"""

import threading
import time
from unittest.mock import patch

import pytest
from sqlalchemy import select

from dealcourier.config import get_config
from dealcourier.db.engine import get_session
from dealcourier.db.models import Listing, SearchTermStat
from dealcourier.scrapers.base import BaseScraper, RawListing


# ─── budgeting ────────────────────────────────────────────────────────────

@pytest.fixture()
def cfg(db):
    return get_config()


def test_budget_shrinks_with_the_delay(cfg):
    """The same 20-minute budget must buy far fewer ricardo queries than tutti
    ones -- ricardo sleeps 30s between requests, tutti 2s."""
    from dealcourier.scheduler.runner import _term_budget

    cfg.platform_time_budget_minutes = 20.0
    cfg.tutti_delay_seconds = 2.0
    cfg.ricardo_delay_seconds = 30.0

    session = get_session()
    try:
        tutti = _term_budget(session, 1, "tutti", 200, share=1.0, cfg=cfg)
        ricardo = _term_budget(session, 1, "ricardo", 200, share=1.0, cfg=cfg)
    finally:
        session.close()

    # 1200s / (2 + 2 fallback) = 300, capped by the 200-term pool.
    assert tutti == 200
    # 1200s / (30 + 2 fallback) = 37.
    assert ricardo == 37


def test_the_budget_is_split_between_hunts(cfg):
    """A marketplace's budget is global and shared. Adding a hunt has to
    shorten everyone's term list, not lengthen the cycle -- ricardo at 30s a
    query cannot afford a second full pass and still fit the interval."""
    from dealcourier.scheduler.runner import _term_budget

    cfg.platform_time_budget_minutes = 20.0
    cfg.ricardo_delay_seconds = 30.0

    session = get_session()
    try:
        alone = _term_budget(session, 1, "ricardo", 200, share=1.0, cfg=cfg)
        of_two = _term_budget(session, 1, "ricardo", 200, share=0.5, cfg=cfg)
        of_four = _term_budget(session, 1, "ricardo", 200, share=0.25, cfg=cfg)
    finally:
        session.close()

    assert alone == 37
    assert of_two == 18
    assert of_four == 9
    # The point: total queries stay bounded however many hunts there are.
    assert of_two * 2 <= alone + 1
    assert of_four * 4 <= alone + 1


def test_budget_uses_measured_request_time(cfg, search_item):
    """Once request times are observed the budget self-corrects rather than
    trusting the 2s fallback forever."""
    from dealcourier.scheduler import term_scoring
    from dealcourier.scheduler.runner import _term_budget

    cfg.platform_time_budget_minutes = 10.0
    cfg.tutti_delay_seconds = 0.0

    session = get_session()
    try:
        term_scoring.record_observation(
            session, search_item, "tutti", "t",
            commits=0, relevant=0, evaluated=0, query_seconds=10.0)
        session.commit()
        # 600s / 10s per query = 60, not 600/2 = 300.
        assert _term_budget(session, search_item, "tutti", 500, 1.0, cfg) == 60
    finally:
        session.close()


def test_zero_budget_means_the_whole_pool(cfg):
    from dealcourier.scheduler.runner import _term_budget

    cfg.platform_time_budget_minutes = 0.0

    session = get_session()
    try:
        assert _term_budget(session, 1, "tutti", 200, 1.0, cfg) == 200
    finally:
        session.close()


def test_terms_are_interleaved_across_hunts(cfg):
    """Round-robin, not hunt-by-hunt. Same total time either way, but the
    second hunt's first alert arrives in minute 1 rather than after the first
    hunt's entire ricardo list -- twenty minutes later."""
    from dealcourier.scheduler.runner import _interleave

    ordered = _interleave([(1, ["a1", "a2", "a3"]), (2, ["b1", "b2"])])
    assert ordered == [
        (1, "a1"), (2, "b1"),
        (1, "a2"), (2, "b2"),
        (1, "a3"),
    ]


def test_interleaving_handles_an_empty_assignment(cfg):
    from dealcourier.scheduler.runner import _interleave

    assert _interleave([]) == []
    assert _interleave([(1, []), (2, ["x"])]) == [(2, "x")]


# ─── per-term queueing and observation recording ──────────────────────────

def fake_scrapers(search_fn):
    """Stand-in scraper classes to drop into runner.SCRAPERS.

    Patching BaseScraper.search is not enough -- it's abstract and every real
    scraper overrides it, so the patch is invisible and the test hits the live
    sites. Replacing the registry is the only reliable seam.
    """
    return {
        name: type(
            f"Fake{name.title()}Scraper",
            (BaseScraper,),
            {
                "platform": name,
                "delay": 0.0,
                "max_terms": 0,
                "search": search_fn,
                "__init__": lambda self, timeout=30: None,
            },
        )
        for name in ("tutti", "ricardo")
    }


def make_search(per_term: dict[str, int], log=None, sleep=0.0):
    """A fake scraper search: `per_term` maps term -> how many listings."""
    def _search(self, term):
        if log is not None:
            log.append(f"search:{self.platform}:{term}")
        if sleep:
            time.sleep(sleep)
        return [
            RawListing(
                platform=self.platform,
                platform_id=f"{self.platform}-{term}-{i}",
                title=f"{term} {i}",
                price=100,
                url=f"https://example.test/{self.platform}/{term}/{i}",
                postcode="8001",
            )
            for i in range(per_term.get(term, 0))
        ]
    return _search


def relevance_eval(relevant_terms: set[str]):
    """Mark listings relevant based on which term found them."""
    def _eval(listing_id):
        session = get_session()
        try:
            listing = session.get(Listing, listing_id)
            listing.evaluated = True
            listing.is_relevant = listing.search_term in relevant_terms
            listing.passed_filters = False
            session.commit()
        finally:
            session.close()
    return _eval


@pytest.fixture()
def cycle(search_item):
    """Run one cycle over a fixed term pool with a stubbed scraper and AI."""

    def _run(pool, per_term, relevant_terms=(), log=None, sleep=0.0, parallel=True):
        import dealcourier.scheduler.runner as runner
        from dealcourier.scheduler import eval_queue

        cfg = get_config()
        cfg.parallel_platforms = parallel
        cfg.platform_time_budget_minutes = 0.0     # use the whole pool
        cfg.tutti_delay_seconds = 0.0
        cfg.ricardo_delay_seconds = 0.0

        eval_queue.start(2)
        scrapers = fake_scrapers(make_search(per_term, log, sleep))
        with patch.dict(runner.SCRAPERS, scrapers, clear=True), \
             patch("dealcourier.scheduler.runner.get_term_pool", lambda si: list(pool)), \
             patch("dealcourier.ai.evaluator.evaluate_listing_single",
                   relevance_eval(set(relevant_terms))), \
             patch("dealcourier.notifications.discord.send_listing_notification",
                   lambda listing: True):
            runner.run_scrape_cycle()

        session = get_session()
        try:
            return session.execute(
                select(SearchTermStat).order_by(SearchTermStat.term)
            ).scalars().all()
        finally:
            session.close()

    return _run


def test_every_queried_term_is_scored_including_the_empty_ones(cycle):
    """A term that finds nothing is the signal that should demote it, so it
    needs an observation just as much as a productive one does."""
    stats = cycle(pool=["good", "dry"], per_term={"good": 2, "dry": 0})

    by_key = {(s.platform, s.term): s for s in stats}
    # 2 platforms x 2 terms
    assert set(by_key) == {
        ("tutti", "good"), ("tutti", "dry"),
        ("ricardo", "good"), ("ricardo", "dry"),
    }
    assert by_key[("tutti", "good")].total_commits == 2
    assert by_key[("tutti", "dry")].total_commits == 0
    assert by_key[("tutti", "dry")].observations == 1


def test_scores_reward_relevance_not_commits(cycle):
    """'junk' commits five times as many listings as 'precise' but none of them
    are the right product, so it must score zero."""
    stats = cycle(
        pool=["precise", "junk"],
        per_term={"precise": 2, "junk": 10},
        relevant_terms=["precise"],
    )
    by_term = {(s.platform, s.term): s for s in stats}

    precise = by_term[("tutti", "precise")]
    junk = by_term[("tutti", "junk")]

    assert precise.decayed_relevant == 2
    assert precise.total_evaluated == 2
    assert junk.decayed_commits == 10      # it did find things...
    assert junk.decayed_relevant == 0      # ...just not the right ones
    assert junk.total_evaluated == 10


def test_results_are_queued_per_term_not_per_platform(cycle):
    """The whole reason for the on_term callback: on ricardo the last term is
    half an hour behind the first, so its results must not wait for it."""
    submitted = []
    import dealcourier.scheduler.runner as runner
    from dealcourier.scheduler import eval_queue

    real_submit = eval_queue.submit
    log = []

    def spy(ids):
        log.append(f"submit:{len(ids)}")
        real_submit(ids)

    with patch.object(runner.eval_queue, "submit", spy):
        cycle(pool=["a", "b"], per_term={"a": 1, "b": 1}, log=log,
              parallel=False)

    # Sequential platforms, so the log is deterministic: each search is
    # followed by its own submit, rather than both submits trailing at the end.
    searches = [i for i, entry in enumerate(log) if entry.startswith("search")]
    submits = [i for i, entry in enumerate(log) if entry.startswith("submit")]
    assert len(submits) == 4
    for search_at, submit_at in zip(searches, submits):
        assert submit_at == search_at + 1, f"queueing was batched: {log}"


def test_listings_are_attributed_to_the_term_that_found_them(cycle):
    cycle(pool=["alpha", "beta"], per_term={"alpha": 2, "beta": 3})

    session = get_session()
    try:
        listings = session.execute(select(Listing)).scalars().all()
    finally:
        session.close()

    counts = {}
    for listing in listings:
        counts[listing.search_term] = counts.get(listing.search_term, 0) + 1
    # 2 platforms each
    assert counts == {"alpha": 4, "beta": 6}


# ─── parallelism ──────────────────────────────────────────────────────────

def test_platforms_are_scraped_concurrently(cycle):
    """A cycle should take as long as the slowest platform, not the sum.
    Ricardo's 30s delay makes it ~85% of a sequential run on its own."""
    active = []
    peak = [0]
    lock = threading.Lock()

    def tracking_search(self, term):
        with lock:
            active.append(self.platform)
            peak[0] = max(peak[0], len(active))
        time.sleep(0.15)
        with lock:
            active.remove(self.platform)
        return []

    import dealcourier.scheduler.runner as runner
    from dealcourier.scheduler import eval_queue

    eval_queue.start(1)
    cfg = get_config()
    cfg.parallel_platforms = True
    cfg.platform_time_budget_minutes = 0.0

    with patch.dict(runner.SCRAPERS, fake_scrapers(tracking_search), clear=True), \
         patch("dealcourier.scheduler.runner.get_term_pool", lambda si: ["a"]):
        runner.run_scrape_cycle()

    assert peak[0] == 2, "tutti and ricardo never ran at the same time"


def test_parallelism_can_be_switched_off(cycle):
    """Sequential mode has to keep working -- it's the fallback if a site
    starts objecting to concurrent traffic."""
    peak = [0]
    active = []
    lock = threading.Lock()

    def tracking_search(self, term):
        with lock:
            active.append(self.platform)
            peak[0] = max(peak[0], len(active))
        time.sleep(0.05)
        with lock:
            active.remove(self.platform)
        return []

    import dealcourier.scheduler.runner as runner
    from dealcourier.scheduler import eval_queue

    eval_queue.start(1)
    cfg = get_config()
    cfg.parallel_platforms = False
    cfg.platform_time_budget_minutes = 0.0

    with patch.dict(runner.SCRAPERS, fake_scrapers(tracking_search), clear=True), \
         patch("dealcourier.scheduler.runner.get_term_pool", lambda si: ["a"]):
        runner.run_scrape_cycle()

    assert peak[0] == 1


def test_one_failing_platform_does_not_sink_the_others(cycle):
    """Scrapers are supposed to fail quietly; a thrown exception in one
    platform thread must not lose the other platform's listings."""
    def flaky_search(self, term):
        if self.platform == "ricardo":
            raise RuntimeError("ricardo is down")
        return [
            RawListing(
                platform=self.platform,
                platform_id=f"{self.platform}-{term}",
                title=term, price=100,
                url=f"https://example.test/{term}", postcode="8001",
            )
        ]

    import dealcourier.scheduler.runner as runner
    from dealcourier.scheduler import eval_queue

    eval_queue.start(1)
    cfg = get_config()
    cfg.platform_time_budget_minutes = 0.0

    with patch.dict(runner.SCRAPERS, fake_scrapers(flaky_search), clear=True), \
         patch("dealcourier.scheduler.runner.get_term_pool", lambda si: ["a"]), \
         patch("dealcourier.ai.evaluator.evaluate_listing_single",
               relevance_eval({"a"})):
        runner.run_scrape_cycle()

    session = get_session()
    try:
        listings = session.execute(select(Listing)).scalars().all()
    finally:
        session.close()
    assert [l.platform for l in listings] == ["tutti"]


# ─── Several hunts, one worker per marketplace ────────────────────────────

def two_hunts(session, platforms=("tutti", "ricardo")):
    from dealcourier.db.models import SearchItem
    from dealcourier.timeutil import utc_now

    ids = []
    for name in ("Hunt A", "Hunt B"):
        item = SearchItem(name=name, enabled=True, platforms=list(platforms),
                          created_at=utc_now(), updated_at=utc_now())
        session.add(item)
        session.flush()
        ids.append(item.id)
    session.commit()
    return ids


@pytest.fixture()
def multi_cycle(db):
    """Run a cycle with two hunts and a stubbed scraper."""

    def _run(pools, per_term, search_fn=None, parallel=True):
        import dealcourier.scheduler.runner as runner
        from dealcourier.scheduler import eval_queue

        session = get_session()
        try:
            ids = two_hunts(session)
        finally:
            session.close()

        cfg = get_config()
        cfg.parallel_platforms = parallel
        cfg.platform_time_budget_minutes = 0.0
        cfg.tutti_delay_seconds = 0.0
        cfg.ricardo_delay_seconds = 0.0

        pool_for = dict(zip(ids, pools))
        eval_queue.start(2)
        with patch.dict(runner.SCRAPERS,
                        fake_scrapers(search_fn or make_search(per_term)), clear=True), \
             patch("dealcourier.scheduler.runner.get_term_pool",
                   lambda si: list(pool_for[si.id])), \
             patch("dealcourier.ai.evaluator.evaluate_listing_single",
                   relevance_eval(set())), \
             patch("dealcourier.notifications.discord.send_listing_notification",
                   lambda listing: True):
            runner.run_scrape_cycle()
        return ids

    return _run


def test_each_marketplace_is_visited_once_for_all_hunts(multi_cycle):
    """The whole point. Looping hunts one at a time meant three hunts cost
    three separate ~20-minute ricardo passes; one worker keeps a cycle bounded
    however many hunts exist."""
    instances = []

    def counting_search(self, term):
        instances.append(id(self))
        return []

    multi_cycle(pools=[["a1", "a2"], ["b1", "b2"]], per_term={},
                search_fn=counting_search)

    # One scraper object per marketplace, not one per (marketplace, hunt).
    assert len(set(instances)) == 2, f"{len(set(instances))} scraper instances"


def test_every_hunt_gets_its_own_run_row(multi_cycle):
    """Runs stay per hunt and span the cycle, so the Engine table's Hunt
    column and all per-hunt analytics keep working."""
    from dealcourier.db.models import ScrapeRun

    ids = multi_cycle(pools=[["a"], ["b"]], per_term={"a": 2, "b": 3})

    session = get_session()
    try:
        runs = session.execute(select(ScrapeRun)).scalars().all()
        by_hunt = {r.search_item_id: r for r in runs}
    finally:
        session.close()

    assert sorted(by_hunt) == sorted(ids)
    assert all(r.status == "completed" for r in runs)
    # Each hunt is credited only with what its own terms found, summed over the
    # marketplaces it runs on: 2 listings x 2 marketplaces, and 3 x 2.
    assert by_hunt[ids[0]].listings_new == 4
    assert by_hunt[ids[1]].listings_new == 6


def test_a_listing_belongs_to_the_hunt_whose_term_found_it(multi_cycle):
    """Deliberate: the `seen` set is shared across hunts, so the first term to
    surface a listing owns it and no other hunt sees it. Accepted because
    evaluation is per hunt -- a shared listing would have no single verdict."""
    ids = multi_cycle(pools=[["shared"], ["shared"]], per_term={"shared": 4})

    session = get_session()
    try:
        listings = session.execute(select(Listing)).scalars().all()
    finally:
        session.close()

    owners = {l.search_item_id for l in listings}
    # 4 listings per marketplace x 2 marketplaces, stored once each...
    assert len(listings) == 8
    # ...and all owned by whichever hunt's copy of the term ran first.
    assert len(owners) == 1 and owners <= set(ids)


def test_per_hunt_platform_rows_are_recorded(multi_cycle):
    from dealcourier.db.models import ScrapeRunPlatform

    ids = multi_cycle(pools=[["a"], ["b"]], per_term={"a": 1, "b": 5})

    session = get_session()
    try:
        rows = session.execute(select(ScrapeRunPlatform)).scalars().all()
        runs = {r.id: r for r in session.execute(
            select(__import__("dealcourier.db.models", fromlist=["ScrapeRun"]).ScrapeRun)
        ).scalars()}
    finally:
        session.close()

    # One row per (hunt, marketplace).
    assert len(rows) == 4
    per_hunt = {}
    for row in rows:
        per_hunt.setdefault(runs[row.scrape_run_id].search_item_id, 0)
        per_hunt[runs[row.scrape_run_id].search_item_id] += row.listings_new
    assert per_hunt[ids[0]] == 2      # 1 listing x 2 marketplaces
    assert per_hunt[ids[1]] == 10     # 5 listings x 2 marketplaces
