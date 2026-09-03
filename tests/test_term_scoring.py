"""Search-term effectiveness scoring and weighted sampling.

The properties asserted here are the ones that make the bandit safe to run
unattended: no term can be permanently starved, the reward is relevance rather
than raw volume, and the budget is derived from measured cost rather than a
hand-tuned constant.
"""

import random
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select

from dealcourier.db.engine import get_session
from dealcourier.db.models import SearchItem, SearchTermStat
from dealcourier.scheduler import term_scoring
from dealcourier.timeutil import utc_now


# Default observations is above `min_runs_before_trimming` so these rows count
# as fully judged. A term with fewer runs is deliberately protected from being
# trimmed -- see test_a_term_is_not_trimmed_until_it_has_had_a_fair_chance.
def stat(term, *, observations=40, relevant=0.0, runs=10.0, last_used=None):
    """An in-memory stat row, not persisted -- select_terms only reads it."""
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

def test_whole_pool_is_used_when_the_budget_covers_it():
    pool = ["a", "b", "c"]
    assert term_scoring.select_terms(pool, {}, budget=10) == pool
    assert term_scoring.select_terms(pool, {}, budget=3) == pool


def test_unproven_terms_are_always_included():
    """Cold start: a new term must be queried, whatever the proven ones score."""
    pool = [f"old{i}" for i in range(20)] + ["brand new"]
    stats = {t: stat(t, relevant=9.0) for t in pool if t != "brand new"}

    for _ in range(20):
        chosen = term_scoring.select_terms(pool, stats, budget=5,
                                           rng=random.Random())
        assert "brand new" in chosen


def test_budget_is_respected_and_terms_are_unique():
    pool = [f"t{i}" for i in range(50)]
    stats = {t: stat(t, relevant=float(i)) for i, t in enumerate(pool)}
    rng = random.Random(1)

    for budget in (1, 7, 25, 49):
        chosen = term_scoring.select_terms(pool, stats, budget=budget, rng=rng)
        assert len(chosen) == budget
        assert len(set(chosen)) == budget
        assert set(chosen) <= set(pool)


def test_high_scoring_terms_are_picked_far_more_often():
    """The point of the whole exercise: query time goes where it pays."""
    pool = [f"dud{i}" for i in range(20)] + ["winner"]
    stats = {t: stat(t, relevant=0.0) for t in pool}
    stats["winner"] = stat("winner", relevant=50.0)
    rng = random.Random(7)

    hits = sum(
        "winner" in term_scoring.select_terms(pool, stats, budget=3, rng=rng)
        for _ in range(200)
    )
    # Uniform sampling would land it in roughly 3/21 = 14% of runs.
    assert hits > 150, f"winner only chosen {hits}/200 times"


def test_duds_are_eventually_re_tested():
    """A zero-scoring term must be able to come back. The exploit weights give
    it essentially no chance, so recovery rides entirely on the least-recently-
    used exploration slots -- which means it only works if `last_used_at`
    actually advances, as it does after each recorded observation."""
    now = utc_now()
    pool = [f"dud{i}" for i in range(20)] + ["winner"]
    stats = {
        t: stat(t, relevant=0.0, last_used=now - timedelta(hours=i))
        for i, t in enumerate(pool)
    }
    stats["winner"] = stat("winner", relevant=50.0, last_used=now)
    rng = random.Random(3)

    seen = set()
    for run in range(60):
        chosen = term_scoring.select_terms(pool, stats, budget=3, rng=rng)
        seen.update(chosen)
        # What a real run does next: record_observation stamps last_used_at.
        for term in chosen:
            stats[term].last_used_at = now + timedelta(hours=run)

    assert len(seen) == len(pool), f"never sampled: {set(pool) - seen}"


def test_stale_terms_get_exploration_slots():
    """Scores go stale if a term is never re-run. The least-recently-used
    proven terms are refreshed regardless of score."""
    now = utc_now()
    pool = [f"t{i}" for i in range(40)]
    stats = {
        t: stat(t, relevant=10.0, last_used=now - timedelta(hours=1))
        for t in pool
    }
    stats["forgotten"] = stat("forgotten", relevant=0.0,
                              last_used=now - timedelta(days=30))
    pool.append("forgotten")

    rng = random.Random(11)
    for _ in range(10):
        chosen = term_scoring.select_terms(pool, stats, budget=20, rng=rng)
        assert "forgotten" in chosen


def test_zero_budget_selects_nothing():
    assert term_scoring.select_terms(["a", "b"], {}, budget=0) == []


def test_too_many_unproven_terms_are_sampled_not_truncated():
    """With a fresh 200-term pool and a 40-term budget, taking the first 40
    every run would mean terms 41-200 are never measured at all."""
    pool = [f"t{i}" for i in range(200)]
    rng = random.Random(5)

    seen = set()
    for _ in range(20):
        chosen = term_scoring.select_terms(pool, {}, budget=40, rng=rng)
        assert len(chosen) == 40
        seen.update(chosen)
    assert len(seen) > 150, f"only {len(seen)}/200 terms ever tried"


# ─── early stopping ───────────────────────────────────────────────────────

def test_dead_tail_is_not_queried():
    """The saving the whole rule exists for: a term reliably returning nothing
    costs 30 seconds on ricardo and buys nothing."""
    pool = ["good", "alsogood", "dead1", "dead2", "dead3"]
    stats = {t: stat(t, relevant=0.0) for t in pool}
    stats["good"] = stat("good", relevant=20.0)
    stats["alsogood"] = stat("alsogood", relevant=15.0)

    chosen = term_scoring.select_terms(pool, stats, budget=5, rng=random.Random(1))
    assert "good" in chosen and "alsogood" in chosen
    assert len(chosen) < len(pool), "the dead terms were queried anyway"


def test_early_stopping_never_touches_unproven_terms():
    """Unproven terms score optimistically but have no track record. Trimming
    them would mean a new term is dropped before it is ever measured."""
    pool = ["dead1", "dead2", "dead3", "fresh"]
    stats = {t: stat(t, relevant=0.0) for t in pool if t != "fresh"}

    chosen = term_scoring.select_terms(pool, stats, budget=4, rng=random.Random(1))
    assert "fresh" in chosen


def test_early_stopping_never_empties_a_run():
    """If the entire pool has gone dead the platform must still query a few
    terms, or it goes permanently silent and can never notice a recovery."""
    pool = [f"dead{i}" for i in range(30)]
    stats = {t: stat(t, relevant=0.0) for t in pool}

    chosen = term_scoring.select_terms(pool, stats, budget=30, rng=random.Random(1))
    assert len(chosen) >= 3      # the 10% floor
    assert set(chosen) <= set(pool)


def test_early_stopping_can_be_disabled():
    pool = ["good"] + [f"dead{i}" for i in range(5)]
    stats = {t: stat(t, relevant=0.0) for t in pool}
    stats["good"] = stat("good", relevant=20.0)

    chosen = term_scoring.select_terms(
        pool, stats, budget=6, rng=random.Random(1),
        tune=replace(term_scoring.Tuning(), tail_min_yield=0.0))
    assert set(chosen) == set(pool)


def test_a_marginal_term_survives_the_cut():
    """The threshold is on expected yield, not on being below the best term."""
    pool = ["good", "marginal"]
    stats = {
        "good": stat("good", relevant=20.0),
        # 5 relevant listings over 10 runs is well above the 0.25 threshold.
        "marginal": stat("marginal", relevant=5.0),
    }
    chosen = term_scoring.select_terms(pool, stats, budget=2, rng=random.Random(1))
    assert set(chosen) == {"good", "marginal"}


# ─── measured cost ────────────────────────────────────────────────────────

def test_request_time_falls_back_before_it_is_measured(db, search_item):
    session = get_session()
    try:
        assert term_scoring.measured_request_seconds(
            session, search_item, "tutti", fallback=2.0) == 2.0
    finally:
        session.close()


def test_terms_endpoint_reports_what_the_sampler_knows(db, search_item):
    """The sampler silently stops querying unproductive terms, so the UI needs
    to be able to say why a term went missing."""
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

    payload = search_item_terms(search_item)

    assert payload["pool_size"] == 3
    assert payload["unqueried"] == ["never queried"]

    rows = {t["term"]: t for t in payload["platforms"]["tutti"]}
    # Ordered best-first, which is the order the sampler favours.
    assert [t["term"] for t in payload["platforms"]["tutti"]] == ["good", "dead"]
    assert rows["good"]["proven"] is True
    assert rows["good"]["relevant"] == 12
    assert rows["dead"]["score"] == 0
    assert rows["good"]["seconds_per_query"] == 2.0


def test_request_time_is_measured_from_observations(db, search_item):
    session = get_session()
    try:
        for term in ("a", "b"):
            term_scoring.record_observation(
                session, search_item, "tutti", term,
                commits=0, relevant=0, evaluated=0, query_seconds=4.0)
        session.commit()
        assert term_scoring.measured_request_seconds(
            session, search_item, "tutti", fallback=2.0) == pytest.approx(4.0)
    finally:
        session.close()


# ─── Not judging a term before it has had a chance ────────────────────────

def test_a_term_is_not_trimmed_until_it_has_had_a_fair_chance():
    """Measured on a settled hunt: ~0.005 relevant listings per term per run.
    At that density a perfectly good term reads exactly zero for many runs, so
    trimming on a handful of observations cut a 91-term pool to 10 and dropped
    scrape runs from 20 minutes to 4."""
    pool = ["good"] + [f"young{i}" for i in range(10)]
    stats = {t: stat(t, observations=4, relevant=0.0) for t in pool}
    stats["good"] = stat("good", observations=40, relevant=20.0)

    chosen = term_scoring.select_terms(pool, stats, budget=11, rng=random.Random(1))
    assert set(chosen) == set(pool), "young terms were written off too early"


def test_a_term_with_a_long_record_of_nothing_is_still_trimmed():
    """The guard delays judgement, it must not prevent it."""
    pool = ["good"] + [f"dead{i}" for i in range(10)]
    stats = {t: stat(t, observations=60, relevant=0.0) for t in pool}
    stats["good"] = stat("good", observations=60, relevant=20.0)

    chosen = term_scoring.select_terms(pool, stats, budget=11, rng=random.Random(1))
    assert "good" in chosen
    assert len(chosen) < len(pool)


def test_tuning_comes_from_the_hunt(db):
    """Per hunt, not global: a cutoff that keeps a narrow hunt's pool alive
    will strip a broad one. The shipped defaults were wrong for a real
    workload, so these have to be reachable without a code edit."""
    hunt = SearchItem(
        name="x", term_decay=0.5, term_min_observations=9,
        term_exploration_share=0.4, term_tail_min_yield=0.75,
        term_min_runs_before_trimming=11)

    tune = term_scoring.tuning(hunt)
    assert (tune.decay, tune.min_observations, tune.exploration_share,
            tune.tail_min_yield, tune.min_runs_before_trimming) == (0.5, 9, 0.4, 0.75, 11)


def test_unset_tuning_fields_inherit_the_defaults(db):
    """NULL means "inherited", so a slider nobody touched behaves as shipped
    and an upgraded database changes nothing."""
    defaults = term_scoring.Tuning()
    partly_set = SearchItem(name="x", term_tail_min_yield=0.5)

    tune = term_scoring.tuning(partly_set)
    assert tune.tail_min_yield == 0.5
    assert tune.decay == defaults.decay
    assert tune.min_observations == defaults.min_observations
    assert tune.min_runs_before_trimming == defaults.min_runs_before_trimming

    # No hunt at all (a bare call) is all defaults.
    assert term_scoring.tuning() == defaults


def test_a_higher_min_observations_keeps_terms_in_the_guaranteed_pool(db):
    """Raising the bar should mean more terms are force-included, not fewer."""
    pool = [f"t{i}" for i in range(20)]
    stats = {t: stat(t, observations=5, relevant=0.0) for t in pool}

    strict = replace(term_scoring.Tuning(), min_observations=10)
    chosen = term_scoring.select_terms(pool, stats, budget=8,
                                       rng=random.Random(2), tune=strict)
    # All of them now count as unproven, so the budget is filled by sampling
    # them rather than by exploiting a score none of them has earned.
    assert len(chosen) == 8
    assert set(chosen) <= set(pool)
