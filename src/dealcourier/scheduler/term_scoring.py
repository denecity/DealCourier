"""Search-term effectiveness scoring and weighted sampling.

Once a search item settles — the backlog exhausted, each cycle surfacing only
genuinely new postings — the term pool is heavily skewed. A small minority of
terms account for most of the *relevant* new listings; the rest cost query time
and return duplicates or junk.

This module keeps a per-`(search_item, platform, term)` score and samples each
run's term list from it, so scarce query time goes where it pays.

Three decisions worth knowing:

**Reward is relevance, not commits.** Scoring raw commits would rank a broad
term that commits 200 irrelevant listings above a precise one committing 20
relevant ones — promoting exactly the terms that waste evaluation budget. Deal
quality (price, profit, value factor) is excluded on purpose: that's a property
of the market on a given day, whereas relevance is a property of the term.

**Sampling, not top-N.** Deterministic ranking locks onto whatever won early.
Weighted random sampling keeps the pool alive.

**A reserved exploration floor.** Terms below the cold-start threshold are
always included, and a fraction of every run is spent re-testing terms that
haven't run lately, so scores don't go stale. Without this, a rule that favours
high scores would starve exactly the terms whose scores need refreshing.
"""

import logging
import math
import random
from dataclasses import dataclass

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
    exploration_share: float = 0.10
    tail_min_yield: float = 0.02
    min_runs_before_trimming: int = 25
    # Score given to an unmeasured term. Optimistic on purpose: the bandit
    # should be curious about terms it hasn't tried.
    optimistic_score: float = 1.0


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
        exploration_share=pick("term_exploration_share", defaults.exploration_share),
        tail_min_yield=pick("term_tail_min_yield", defaults.tail_min_yield),
        min_runs_before_trimming=pick("term_min_runs_before_trimming",
                                      defaults.min_runs_before_trimming),
    )

# Back-compat aliases onto the Tuning defaults. Everything that varies is read
# from config via tuning(); these exist so callers that only want the shipped
# value (tests, docs, the analytics blurb) have one name to reach for.
DECAY = Tuning.decay
MIN_OBSERVATIONS = Tuning.min_observations
EXPLORATION_SHARE = Tuning.exploration_share
OPTIMISTIC_SCORE = Tuning.optimistic_score
DEFAULT_TAIL_MIN_YIELD = Tuning.tail_min_yield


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

    stat.decayed_relevant = (stat.decayed_relevant or 0.0) * DECAY + relevant
    stat.decayed_commits = (stat.decayed_commits or 0.0) * DECAY + commits
    stat.decayed_runs = (stat.decayed_runs or 0.0) * DECAY + 1.0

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


def measured_request_seconds(session, search_item_id: int, platform: str,
                             fallback: float) -> float:
    """Mean observed seconds per HTTP query for a platform, else `fallback`.

    Excludes the configured inter-request delay -- callers add that themselves,
    since it's a known constant while the request time is not. Measured rather
    than assumed so the time budget self-corrects when a site gets slower.
    """
    rows = session.execute(
        select(SearchTermStat.avg_query_seconds).where(
            SearchTermStat.search_item_id == search_item_id,
            SearchTermStat.platform == platform,
            SearchTermStat.avg_query_seconds.is_not(None),
        )
    ).scalars().all()
    if not rows:
        return max(fallback, 0.1)
    return max(sum(rows) / len(rows), 0.1)


def select_terms(
    pool: list[str],
    stats: dict[str, SearchTermStat],
    budget: int,
    rng: random.Random | None = None,
    tune: Tuning | None = None,
) -> list[str]:
    """Pick up to `budget` terms from `pool`, weighted by score.

    Order of precedence:

    1. **Unproven terms** (below MIN_OBSERVATIONS) — always included, so every
       term gets a fair chance to establish a score. If they alone exceed the
       budget, a random subset is taken so no term is permanently starved by
       pool ordering.
    2. **Exploration slots** (EXPLORATION_SHARE of the budget) — the
       least-recently-used proven terms, keeping scores from going stale.
    3. **The remainder** — weighted random sampling without replacement over
       the rest, weighted by score.

    Then the exploit picks whose cumulative expected yield falls below
    `tail_min_yield` are dropped: no point spending 30 ricardo-seconds on a term
    that has reliably returned nothing. This runs *only* over group 3 — groups 1
    and 2 are low-expected-yield by definition (that's why they need measuring),
    so a stopping rule allowed to touch them would silently delete the very
    mechanism that keeps scores fresh.

    Returns the whole pool when the budget covers it and nothing is proven dead.
    """
    rng = rng or random
    tune = tune or Tuning()
    if budget <= 0:
        return []

    unproven = [t for t in pool if stats.get(t) is None
                or (stats[t].observations or 0) < tune.min_observations]
    unproven_set = set(unproven)
    proven = [t for t in pool if t not in unproven_set]

    if budget >= len(pool):
        # Everything fits; only the dead tail is still worth trimming.
        return unproven + _trim_dead_tail(proven, stats, tune)

    if len(unproven) >= budget:
        return rng.sample(unproven, budget)

    chosen = list(unproven)
    remaining = budget - len(chosen)

    # Exploration: refresh whatever has gone longest without being run. At least
    # one slot whenever there is anything proven to re-check -- flooring 10% of a
    # small budget to zero would remove the only route by which a term that has
    # gone quiet can ever be tried again, since the exploit weights give it
    # essentially no chance.
    explore_slots = min(
        max(1, math.ceil(budget * tune.exploration_share)), remaining, len(proven)
    )
    if explore_slots > 0:
        stale = sorted(
            proven,
            key=lambda t: (stats[t].last_used_at or utc_now().min, t),
        )[:explore_slots]
        chosen.extend(stale)
        stale_set = set(stale)
        proven = [t for t in proven if t not in stale_set]
        remaining = budget - len(chosen)

    # Exploit: weighted sampling without replacement over what's left.
    candidates = list(proven)
    weights = [max(score(stats.get(t), tune), 1e-6) for t in candidates]
    exploited: list[str] = []
    for _ in range(min(remaining, len(candidates))):
        total = sum(weights)
        if total <= 0:
            exploited.extend(rng.sample(candidates, min(remaining, len(candidates))))
            break
        pick = rng.uniform(0, total)
        cumulative = 0.0
        for i, w in enumerate(weights):
            cumulative += w
            if pick <= cumulative:
                exploited.append(candidates.pop(i))
                weights.pop(i)
                break

    return chosen + _trim_dead_tail(exploited, stats, tune)


def _trim_dead_tail(
    terms: list[str], stats: dict[str, SearchTermStat], tune: Tuning
) -> list[str]:
    """Drop the lowest-yield terms while the whole remaining tail is worthless.

    Sorted by expected yield, the tail sum is monotonic, so this reduces to
    truncation and needs no runtime loop -- keep the top K such that everything
    below contributes less than `threshold` expected relevant listings.
    """
    threshold = tune.tail_min_yield
    if threshold <= 0 or not terms:
        return terms

    # A term is only eligible to be cut once it has had a real chance. Measured
    # on a settled hunt: ~0.005 relevant listings per term per run, so after a
    # handful of runs a perfectly good term still reads exactly zero and is
    # indistinguishable from a dead one. Trimming on that evidence took a
    # 91-term pool down to 10 and cut scrape runs to 4 minutes.
    original = terms
    eligible = [t for t in terms
                if (getattr(stats.get(t), "observations", 0) or 0)
                >= tune.min_runs_before_trimming]
    if not eligible:
        return terms
    protected = set(terms) - set(eligible)
    terms = eligible

    # Ties break towards the least recently used, so when a whole pool has gone
    # dead the survivors rotate instead of the same few being re-queried forever.
    def rank_key(term: str):
        stat = stats.get(term)
        last_used = getattr(stat, "last_used_at", None) or utc_now().min
        return (-score(stat, tune), last_used)

    ranked = sorted(terms, key=rank_key)
    keep = len(ranked)
    tail = 0.0
    for term in reversed(ranked):
        tail += score(stats.get(term), tune)
        if tail >= threshold:
            break
        keep -= 1

    # Never trim to nothing. If every term has gone dead the honest answer is
    # still to keep querying a few, or the platform goes permanently silent and
    # can never notice the market changing back.
    keep = max(keep, math.ceil(tune.exploration_share * len(ranked)), 1)

    # Preserve the caller's ordering; only membership changes. Terms too young
    # to judge are carried through untouched.
    kept = set(ranked[:keep]) | protected
    return [t for t in original if t in kept]
