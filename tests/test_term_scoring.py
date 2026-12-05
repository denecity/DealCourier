"""Search-term effectiveness scoring and Thompson sampling.

The properties asserted here are the ones that make the bandit safe to run
unattended: no term can be permanently starved, and the reward is relevance
rather than raw volume.
"""

import random
from collections import Counter
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select

from dealcourier.db.engine import get_session
from dealcourier.db.models import SearchItem, SearchTermStat
from dealcourier.scheduler import term_scoring
from dealcourier.timeutil import utc_now


def stat(term, *, observations=40, relevant=0.0, runs=10.0, last_used=None):
    """An in-memory stat row, not persisted -- pick only reads it."""
    return SearchTermStat(
        term=term,
        observations=observations,
        decayed_relevant=relevant,
        decayed_runs=runs,
        last_used_at=last_used or utc_now(),
    )


# ─── scoring ──────────────────────────────────────────────────────────────

def test_unproven_terms_score_optimistically():
    """A term nobody has measured must look attractive, not worthless -- the
    alternative is that it never gets tried and never gets measured."""
    assert term_scoring.score(None) == term_scoring.OPTIMISTIC_SCORE
    assert term_scoring.score(stat("x", observations=1, relevant=0.0)) == \
        term_scoring.OPTIMISTIC_SCORE


def test_score_is_relevant_per_run():
    assert term_scoring.score(stat("x", relevant=5.0, runs=10.0)) == 0.5


def test_reward_is_relevance_not_volume(db, search_item):
    """A term that commits 100 irrelevant listings must rank below one that
    commits 5 relevant ones. Scoring commits would promote exactly the terms
    that flood the evaluation queue with junk."""
    session = get_session()
    try:
        term_scoring.record_observation(
            session, search_item, "tutti", "broad",
            commits=100, relevant=0, evaluated=100)
        term_scoring.record_observation(
            session, search_item, "tutti", "precise",
            commits=5, relevant=5, evaluated=5)
        session.commit()

        stats = term_scoring.get_stats(session, search_item, "tutti")
        # Both are still unproven after one observation, so compare the raw
        # decayed values rather than score().
        assert stats["broad"].decayed_relevant == 0
        assert stats["precise"].decayed_relevant == 5
        assert stats["broad"].decayed_commits == 100
    finally:
        session.close()


def test_repeated_observations_decay_old_evidence(db, search_item):
    """Old runs must fade, or a term that was good months ago stays good."""
    session = get_session()
    try:
        term_scoring.record_observation(
            session, search_item, "tutti", "t", commits=10, relevant=10, evaluated=10)
        session.commit()
        first = term_scoring.get_stats(session, search_item, "tutti")["t"]
        assert first.decayed_relevant == 10

        # A dry run: nothing found.
        term_scoring.record_observation(
            session, search_item, "tutti", "t", commits=0, relevant=0, evaluated=0)
        session.commit()
        second = term_scoring.get_stats(session, search_item, "tutti")["t"]

        assert second.decayed_relevant == pytest.approx(10 * term_scoring.DECAY)
        assert second.decayed_runs == pytest.approx(1 * term_scoring.DECAY + 1)
        assert second.observations == 2
        # Lifetime totals never decay -- they're the audit trail.
        assert second.total_relevant == 10
        assert second.total_commits == 10
    finally:
        session.close()


def test_one_row_per_item_platform_term(db, search_item):
    """The same term on two platforms is scored separately: a term that works
    on tutti can be worthless on ricardo."""
    session = get_session()
    try:
        for platform in ("tutti", "ricardo"):
            term_scoring.record_observation(
                session, search_item, platform, "same term",
                commits=1, relevant=1, evaluated=1)
        term_scoring.record_observation(
            session, search_item, "tutti", "same term",
            commits=1, relevant=1, evaluated=1)
        session.commit()

        rows = session.execute(select(SearchTermStat)).scalars().all()
        assert len(rows) == 2
        assert {r.platform: r.observations for r in rows} == {"tutti": 2, "ricardo": 1}
    finally:
        session.close()


# ─── sampling ─────────────────────────────────────────────────────────────

def test_an_empty_pool_picks_nothing():
    assert term_scoring.pick([], {}) is None


def test_never_run_terms_are_tried_first():
    stats = {"old": stat("old")}
    assert term_scoring.pick(["old", "new"], stats, rng=random.Random(1)) == "new"


def test_unproven_terms_go_least_recently_used_first():
    """Below min_observations a term is still being measured; the one tried
    longest ago is next, so a fresh pool is walked rather than resampled."""
    now = utc_now()
    stats = {"a": stat("a", observations=1, last_used=now),
             "b": stat("b", observations=1, last_used=now - timedelta(hours=1))}
    assert term_scoring.pick(["a", "b"], stats) == "b"


def test_high_scoring_terms_are_picked_far_more_often():
    pool = ["winner"] + [f"dud{i}" for i in range(9)]
    stats = {t: stat(t, relevant=0.0) for t in pool}
    stats["winner"] = stat("winner", relevant=8.0)
    rng = random.Random(7)
    counts = Counter(term_scoring.pick(pool, stats, rng=rng) for _ in range(1000))
    assert counts["winner"] > 800


def test_duds_are_still_re_tested_now_and_then():
    """The counters decay, so a term that has found nothing is never written
    off: it must keep winning the occasional draw, or a market that changes
    back would go unnoticed."""
    pool = ["good", "quiet"]
    stats = {"good": stat("good", relevant=1.0), "quiet": stat("quiet", relevant=0.0)}
    rng = random.Random(3)
    counts = Counter(term_scoring.pick(pool, stats, rng=rng) for _ in range(2000))
    assert 0 < counts["quiet"] < counts["good"]


def test_a_dead_pool_rotates_rather_than_fixating():
    pool = [f"t{i}" for i in range(10)]
    stats = {t: stat(t) for t in pool}
    rng = random.Random(5)
    assert len({term_scoring.pick(pool, stats, rng=rng) for _ in range(200)}) == 10


def test_a_higher_min_observations_keeps_terms_in_the_cold_start(db):
    """Raising the bar should mean more terms count as unproven: a term with
    five observations is then still walked in order, not sampled."""
    now = utc_now()
    stats = {"a": stat("a", observations=5, relevant=9.0, last_used=now),
             "b": stat("b", observations=5, relevant=0.0, last_used=now - timedelta(hours=1))}
    strict = replace(term_scoring.Tuning(), min_observations=10)
    assert term_scoring.pick(["a", "b"], stats, tune=strict) == "b"


def test_decay_comes_from_the_caller(db, search_item):
    session = get_session()
    try:
        for _ in range(2):
            term_scoring.record_observation(session, search_item, "tutti", "x",
                                            commits=0, relevant=4, evaluated=4, decay=0.5)
        session.commit()
        row = session.execute(select(SearchTermStat)).scalar_one()
        assert row.decayed_relevant == pytest.approx(4 * 0.5 + 4)
    finally:
        session.close()


def test_terms_endpoint_reports_what_the_sampler_knows(db, search_item):
    """The sampler silently stops querying unproductive terms, so the UI needs
    to be able to say why a term went missing."""
    from conftest import admin_id
    from dealcourier.web.routers.search_items import search_item_terms

    session = get_session()
    try:
        item = session.get(SearchItem, search_item)
        item.cached_search_terms = ["good", "dead", "never queried"]
        for _ in range(3):
            term_scoring.record_observation(
                session, search_item, "tutti", "good",
                commits=4, relevant=4, evaluated=4, query_seconds=2.0)
            term_scoring.record_observation(
                session, search_item, "tutti", "dead",
                commits=0, relevant=0, evaluated=0, query_seconds=2.0)
        session.commit()
    finally:
        session.close()

    payload = search_item_terms(search_item, user_id=admin_id())

    assert payload["pool_size"] == 3
    assert payload["unqueried"] == ["never queried"]

    rows = {t["term"]: t for t in payload["platforms"]["tutti"]}
    # Ordered best-first, which is the order the sampler favours.
    assert [t["term"] for t in payload["platforms"]["tutti"]] == ["good", "dead"]
    assert rows["good"]["proven"] is True
    assert rows["good"]["relevant"] == 12
    assert rows["dead"]["score"] == 0
    assert rows["good"]["seconds_per_query"] == 2.0


def test_tuning_comes_from_the_hunt(db):
    """Per hunt, not global: what keeps a narrow hunt's pool alive differs
    from a broad one's, so these have to be reachable without a code edit."""
    hunt = SearchItem(name="x", term_decay=0.5, term_min_observations=9)
    tune = term_scoring.tuning(hunt)
    assert (tune.decay, tune.min_observations) == (0.5, 9)


def test_unset_tuning_fields_inherit_the_defaults(db):
    """NULL means "inherited", so a slider nobody touched behaves as shipped
    and an upgraded database changes nothing."""
    defaults = term_scoring.Tuning()
    tune = term_scoring.tuning(SearchItem(name="x", term_decay=0.5))
    assert tune.decay == 0.5
    assert tune.min_observations == defaults.min_observations
    # No hunt at all (a bare call) is all defaults.
    assert term_scoring.tuning() == defaults
