"""Search-term effectiveness scoring and Thompson sampling.

Once a hunt settles -- the backlog exhausted, each query surfacing only
genuinely new postings -- the term pool is heavily skewed. A small minority of
terms account for most of the *relevant* new listings; the rest cost query time
and return duplicates or junk.

This module keeps a per-`(search_item, platform, term)` score and picks each
query's term from it, so scarce query time goes where it pays.

Two decisions worth knowing:

**Reward is relevance, not commits.** Scoring raw commits would rank a broad
term that commits 200 irrelevant listings above a precise one committing 20
relevant ones -- promoting exactly the terms that waste evaluation budget. Deal
quality (price, profit, value factor) is excluded on purpose: that's a property
of the market on a given day, whereas relevance is a property of the term.

**Thompson sampling, not top-N.** Each term's yield has a Gamma posterior over
its decayed counters; a draw from each picks the term. A proven term wins most
draws, but an uncertain one still wins some, which is the exploration a
deterministic ranking (or v1's trimmed weighted runs) had to bolt on. The
counters decay, so no posterior ever becomes certain and a quiet term is
always re-tried now and then. Terms below `min_observations` are tried first,
least recently used first, so every term gets a fair start.
"""

import logging
import random
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select

from dealcourier.db.models import SearchTermStat
from dealcourier.timeutil import utc_now

logger = logging.getLogger("dealcourier.scheduler.term_scoring")


@dataclass(frozen=True)
class Tuning:
    """The knobs that decide which terms get queried.

    Read from config rather than hardcoded, because the right values depend
    entirely on how much a hunt actually finds, and that is not knowable in
    advance. The shipped defaults were once calibrated against nothing and
    pruned a 91-term pool to 10 on a hunt averaging 0.005 relevant listings per
    term per run — every term looked dead because at that density every term
    *looks* dead long before it is.
    """

    decay: float = 0.9
    min_observations: int = 3
    # Score given to an unmeasured term. Optimistic on purpose: the bandit
    # should be curious about terms it hasn't tried.
    optimistic_score: float = 1.0
    # Gamma prior on a term's yield (relevant listings per query): shape and
    # rate. Mean 0.5, so a term that has found nothing in ten decayed queries
    # still draws ~0.05 -- enough to win against other dead ones, never
    # against a term that works.
    prior_shape: float = 0.5
    prior_rate: float = 1.0


def tuning(search_item=None) -> Tuning:
    """This hunt's tuning, falling back per field to the shipped defaults.

    Per hunt rather than global: a value that keeps a narrow hunt's pool alive
    will strip a broad one, and vice versa. Any column left NULL inherits the
    default, so a slider nobody has touched behaves exactly as before.
    """
    defaults = Tuning()
    if search_item is None:
        return defaults

    def pick(attr, fallback):
        value = getattr(search_item, attr, None)
        return fallback if value is None else value

    return Tuning(
        decay=pick("term_decay", defaults.decay),
        min_observations=pick("term_min_observations", defaults.min_observations),
    )

# Back-compat aliases onto the Tuning defaults. Everything that varies is read
# from config via tuning(); these exist so callers that only want the shipped
# value (tests, docs, the analytics blurb) have one name to reach for.
DECAY = Tuning.decay
MIN_OBSERVATIONS = Tuning.min_observations
OPTIMISTIC_SCORE = Tuning.optimistic_score


def get_stats(session, search_item_id: int, platform: str) -> dict[str, SearchTermStat]:
    """Existing stats for one item/platform, keyed by term."""
    rows = session.execute(
        select(SearchTermStat).where(
            SearchTermStat.search_item_id == search_item_id,
            SearchTermStat.platform == platform,
        )
    ).scalars().all()
    return {row.term: row for row in rows}


def score(stat: SearchTermStat | None, tune: Tuning | None = None) -> float:
    """Expected relevant listings per query, or an optimistic value if unproven."""
    tune = tune or Tuning()
    # `or 0` throughout: column defaults are applied on INSERT, so an
    # in-memory row that hasn't been flushed yet still has None here.
    if stat is None or (stat.observations or 0) < tune.min_observations:
        return tune.optimistic_score
    if not stat.decayed_runs:
        return tune.optimistic_score
    return (stat.decayed_relevant or 0.0) / stat.decayed_runs


def record_observation(
    session,
    search_item_id: int,
    platform: str,
    term: str,
    commits: int,
    relevant: int,
    evaluated: int,
    query_seconds: float | None = None,
    decay: float = DECAY,
) -> None:
    """Fold one run's result for one term into its decayed score.

    `relevant` is the count of this term's new listings the model judged to be
    the right category. Listings that never reached the model (prefiltered on
    price) are excluded from `evaluated` and so don't count against the term —
    a price rejection says nothing about whether the term finds the right
    category.
    """
    stat = session.execute(
        select(SearchTermStat).where(
            SearchTermStat.search_item_id == search_item_id,
            SearchTermStat.platform == platform,
            SearchTermStat.term == term,
        )
    ).scalar_one_or_none()

    if stat is None:
        stat = SearchTermStat(
            search_item_id=search_item_id, platform=platform, term=term,
            created_at=utc_now(),
        )
        session.add(stat)

    stat.decayed_relevant = (stat.decayed_relevant or 0.0) * decay + relevant
    stat.decayed_commits = (stat.decayed_commits or 0.0) * decay + commits
    stat.decayed_runs = (stat.decayed_runs or 0.0) * decay + 1.0

    stat.total_commits = (stat.total_commits or 0) + commits
    stat.total_relevant = (stat.total_relevant or 0) + relevant
    stat.total_evaluated = (stat.total_evaluated or 0) + evaluated
    stat.observations = (stat.observations or 0) + 1
    stat.last_used_at = utc_now()

    if query_seconds is not None and query_seconds > 0:
        prev = stat.avg_query_seconds
        stat.avg_query_seconds = (
            query_seconds if prev is None else prev * 0.7 + query_seconds * 0.3
        )


def pick(
    pool: list[str],
    stats: dict[str, SearchTermStat],
    rng: random.Random | None = None,
    tune: Tuning | None = None,
) -> str | None:
    """The term to query next, or None for an empty pool."""
    rng = rng or random
    tune = tune or Tuning()
    if not pool:
        return None
    unproven = [t for t in pool if (getattr(stats.get(t), "observations", 0) or 0) < tune.min_observations]
    if unproven:
        # Never-run terms first, then the least recently run; ties at random
        # so pool order cannot starve anyone.
        return min(unproven, key=lambda t: (getattr(stats.get(t), "last_used_at", None) or datetime.min,
                                            rng.random()))

    def draw(term: str) -> float:
        stat = stats[term]
        return rng.gammavariate(tune.prior_shape + (stat.decayed_relevant or 0.0),
                                1.0 / (tune.prior_rate + (stat.decayed_runs or 0.0)))

    return max(pool, key=draw)
