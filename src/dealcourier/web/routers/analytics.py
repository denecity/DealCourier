"""Per-search-item analytics.

Scoped to one search item rather than aggregated across all of them, because
almost every number here is only interpretable against a single hunt: a 12%
relevance rate is a problem for a narrow hunt and expected for a broad one, and
averaging two hunts together produces a figure that describes neither.

Everything is computed in one request. The dataset is a few thousand rows, so
the cost of doing it properly in SQL and finishing the job in Python is far
below the cost of the round trips a per-chart endpoint would need.
"""

from fastapi import APIRouter
from sqlalchemy import case, func, select

from dealcourier.db.engine import get_session
from dealcourier.db.models import Listing, ScrapeRun, SearchItem, SearchTermStat
from dealcourier.scheduler import term_scoring

router = APIRouter(tags=["analytics"])

# A listing is "prefiltered" when the price gate rejected it before the model
# ever saw it. Detected by the reasoning prefix the evaluator writes, which is
# the only marker distinguishing it from a real evaluation.
PREFILTER_PREFIX = "Prefiltered%"


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return round(ordered[mid], 2)
    return round((ordered[mid - 1] + ordered[mid]) / 2, 2)


def _rate(numerator: int, denominator: int) -> float | None:
    """None rather than 0 when there's nothing to divide by.

    A 0% relevance rate and "no listings evaluated yet" mean opposite things,
    and rendering both as 0% is how a cold start gets mistaken for a failure.
    """
    if not denominator:
        return None
    return round(numerator / denominator, 4)


def _histogram(values: list[float], edges: list[float]) -> list[dict]:
    """Bucket `values` into the half-open ranges described by `edges`.

    The final bucket is open-ended, so an outlier value factor of 40x lands
    somewhere visible instead of stretching the axis flat.
    """
    buckets = []
    for i, low in enumerate(edges):
        high = edges[i + 1] if i + 1 < len(edges) else None
        label = f"{low:g}+" if high is None else f"{low:g}–{high:g}"
        count = sum(
            1 for v in values
            if v >= low and (high is None or v < high)
        )
        buckets.append({"label": label, "count": count, "low": low})
    return buckets


@router.get("/analytics/{item_id}")
def analytics(item_id: int):
    session = get_session()
    try:
        item = session.get(SearchItem, item_id)
        if item is None:
            return {"error": "Search item not found"}

        mine = Listing.search_item_id == item_id
        prefiltered_expr = func.coalesce(Listing.eval_reasoning, "").like(PREFILTER_PREFIX)

        # ── One pass for every count that can be expressed as a filter ──
        totals = session.execute(
            select(
                func.count(Listing.id),
                func.sum(case((prefiltered_expr, 1), else_=0)),
                func.sum(case(((Listing.is_relevant.is_not(None)), 1), else_=0)),
                func.sum(case((Listing.is_relevant == True, 1), else_=0)),
                func.sum(case((Listing.is_relevant == False, 1), else_=0)),
                func.sum(case((Listing.passed_filters == True, 1), else_=0)),
                func.sum(case((Listing.notified == True, 1), else_=0)),
            ).where(mine)
        ).one()
        listings, prefiltered, judged, relevant, irrelevant, passed, notified = (
            int(v or 0) for v in totals
        )

        # Right product but rejected on price: the actionable set, because it
        # says the terms are fine and the thresholds are the thing to loosen.
        relevant_not_passed = session.execute(
            select(func.count(Listing.id)).where(
                mine, Listing.is_relevant == True, Listing.passed_filters == False
            )
        ).scalar() or 0

        # Every stage below must be a subset of the one above it, so these are
        # explicit conjunctions rather than independent counts. Deriving them
        # separately produced a "funnel" where 74 listings passed out of 50
        # relevant ones -- a 148% rate -- because listings evaluated before
        # `is_relevant` existed still carry a pass/fail verdict but no relevance
        # verdict. They are counted under `unjudged` instead.
        relevant_and_passed = session.execute(
            select(func.count(Listing.id)).where(
                mine, Listing.is_relevant == True, Listing.passed_filters == True
            )
        ).scalar() or 0
        passed_and_notified = session.execute(
            select(func.count(Listing.id)).where(
                mine, Listing.is_relevant == True,
                Listing.passed_filters == True, Listing.notified == True,
            )
        ).scalar() or 0

        # ── Distributions ──
        confidences = [
            c for (c,) in session.execute(
                select(Listing.confidence).where(mine, Listing.confidence.is_not(None))
            )
        ]
        factors = [
            f for (f,) in session.execute(
                select(Listing.value_factor).where(mine, Listing.value_factor.is_not(None))
            )
        ]
        passed_factors = [
            f for (f,) in session.execute(
                select(Listing.value_factor).where(
                    mine, Listing.passed_filters == True,
                    Listing.value_factor.is_not(None),
                )
            )
        ]
        distances = [
            d for (d,) in session.execute(
                select(Listing.distance_km).where(mine, Listing.distance_km.is_not(None))
            )
        ]
        prices = [p for (p,) in session.execute(select(Listing.price).where(mine))]

        # ── Per platform ──
        platform_rows = session.execute(
            select(
                Listing.platform,
                func.count(Listing.id),
                func.sum(case((Listing.is_relevant == True, 1), else_=0)),
                func.sum(case((Listing.passed_filters == True, 1), else_=0)),
                func.sum(case((prefiltered_expr, 1), else_=0)),
            ).where(mine).group_by(Listing.platform).order_by(Listing.platform)
        ).all()
        platforms = [
            {
                "platform": row[0],
                "listings": int(row[1] or 0),
                "relevant": int(row[2] or 0),
                "passed": int(row[3] or 0),
                "prefiltered": int(row[4] or 0),
                "relevance_rate": _rate(int(row[2] or 0), int(row[1] or 0) - int(row[4] or 0)),
            }
            for row in platform_rows
        ]

        # ── Runs over time ──
        # Oldest first so the chart reads left to right; capped because the
        # interesting shape (the backlog draining) is in the recent history.
        run_rows = session.execute(
            select(ScrapeRun)
            .where(ScrapeRun.search_item_id == item_id)
            .order_by(ScrapeRun.started_at.desc())
            .limit(60)
        ).scalars().all()
        runs = [
            {
                "started_at": r.started_at.isoformat() if r.started_at else None,
                "status": r.status,
                "found": r.listings_found or 0,
                "new": r.listings_new or 0,
                "evaluated": r.listings_evaluated or 0,
                "passed": r.listings_passed or 0,
                "notified": r.notifications_sent or 0,
                "duration_s": (
                    round((r.finished_at - r.started_at).total_seconds())
                    if r.finished_at and r.started_at else None
                ),
                # The share of what was scraped that hadn't been seen before.
                # Falling towards zero is the signal that the hunt has caught up
                # with the backlog and is now tracking new postings only.
                "new_rate": _rate(r.listings_new or 0, r.listings_found or 0),
            }
            for r in reversed(run_rows)
        ]

        # ── Search terms ──
        stats = session.execute(
            select(SearchTermStat).where(SearchTermStat.search_item_id == item_id)
        ).scalars().all()
        scored = [
            {
                "term": s.term,
                "platform": s.platform,
                "score": round(term_scoring.score(s), 3),
                "proven": (s.observations or 0) >= term_scoring.MIN_OBSERVATIONS,
                "relevant": s.total_relevant or 0,
                "commits": s.total_commits or 0,
                "observations": s.observations or 0,
            }
            for s in stats
        ]
        proven = [t for t in scored if t["proven"]]
        proven.sort(key=lambda t: (-t["score"], t["term"]))

        return {
            "search_item": {"id": item.id, "name": item.name, "enabled": item.enabled},
            "totals": {
                "listings": listings,
                "prefiltered": prefiltered,
                "judged": judged,
                "relevant": relevant,
                "irrelevant": irrelevant,
                "relevant_not_passed": relevant_not_passed,
                "relevant_and_passed": relevant_and_passed,
                "passed": passed,
                "notified": notified,
                # Reached the model but carries no relevance verdict: evaluated
                # before the field existed. Surfaced rather than hidden, because
                # until the backfill clears it every rate below is computed on a
                # partial sample and reads lower than reality.
                "unjudged": max(listings - prefiltered - judged, 0),
            },
            "rates": {
                # Denominator is listings the model actually saw. Including
                # prefiltered ones would understate relevance for any hunt with
                # tight price bounds, since those were rejected on price alone.
                "relevance": _rate(relevant, judged),
                # Both sides restricted to relevance-judged listings, or the
                # rate exceeds 100% -- see relevant_and_passed above.
                "pass_of_relevant": _rate(relevant_and_passed, relevant),
                "pass_of_all": _rate(passed, listings),
                "notified_of_passed": _rate(passed_and_notified, relevant_and_passed),
                "prefiltered_share": _rate(prefiltered, listings),
            },
            "quality": {
                "median_confidence": _median(confidences),
                "median_value_factor": _median(factors),
                "median_value_factor_passed": _median(passed_factors),
                "median_price": _median([float(p) for p in prices]),
                "median_distance_km": _median(distances),
            },
            # Strictly nested, so each bar is a subset of the one above it.
            "funnel": [
                {"label": "Scraped", "value": listings},
                {"label": "Reached the model", "value": listings - prefiltered},
                {"label": "Relevance judged", "value": judged},
                {"label": "Right product", "value": relevant},
                {"label": "Passed filters", "value": relevant_and_passed},
                {"label": "Notified", "value": passed_and_notified},
            ],
            "value_factor_hist": _histogram(
                factors, [0, 0.5, 1.0, 1.5, 2.0, 3.0, 5.0]),
            "confidence_hist": _histogram(
                confidences, [0, 0.2, 0.4, 0.6, 0.8]),
            "distance_hist": _histogram(
                distances, [0, 10, 25, 50, 100, 200]),
            "platforms": platforms,
            "runs": runs,
            "terms": {
                "pool": len((item.cached_search_terms or [])),
                # Per (term, platform), so legitimately larger than the pool.
                "tracked": len(scored),
                "proven": len(proven),
                # Sent rather than hardcoded in the frontend, so the threshold
                # can be retuned in one place without the copy going stale.
                "min_runs": term_scoring.MIN_OBSERVATIONS,
                "best": proven[:10],
                "worst": [t for t in reversed(proven[-10:])],
            },
        }
    finally:
        session.close()
