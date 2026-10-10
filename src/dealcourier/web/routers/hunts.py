"""Hunt list and triage endpoints for the redesigned UI.

"Hunt" is the redesign's name for a search item. The API keeps saying
`search-items` where it already did — a half-renamed API is worse than a
slightly stale one — but everything new here uses the new word.

Two things live here that the old UI had no room for:

* **One call for the whole hunt list.** The Hunts table shows per-hunt metrics
  for every hunt at once; asking `/api/analytics/{id}` once per row would be
  four round trips to render four lines.
* **The diagnosis.** The verdict ("terms working, thresholds tight") was
  computed in the frontend and buried behind a tab and a dropdown. It is the
  most useful sentence the app can say, so it belongs in the list.
"""

from datetime import timedelta

from fastapi import APIRouter, Query
from pydantic import BaseModel
from sqlalchemy import case, func, select

from dealcourier.db.engine import get_session
from dealcourier.db.models import Listing, ScrapeRun, SearchItem, SearchTermStat
from dealcourier.scheduler import term_scoring
from dealcourier.timeutil import utc_now

router = APIRouter(tags=["hunts"])

PREFILTER_PREFIX = "Prefiltered%"


def _diagnose(totals: dict, enabled: bool, kind: str = "goods") -> dict:
    """One sentence saying what to do about this hunt, plus a severity.

    Severity maps to the design's accent semantics: mint = fine, peach =
    near-miss/tune, rose = broken, dim = not running.
    """
    if not enabled:
        return {"text": "Paused", "severity": "idle"}

    judged = totals["judged"]
    if not judged:
        return {"text": "No listings judged yet", "severity": "idle"}

    relevance = totals["relevant"] / judged
    if relevance < 0.3:
        share = round((1 - relevance) * 100)
        fix = ("check the categories and search areas" if kind == "property"
               else "the search terms need work")
        return {
            "text": f"{share}% wrong product — {fix}",
            "severity": "bad",
        }
    if totals["relevant_not_passed"] > max(totals["passed"] * 3, 10):
        lead = "Right homes" if kind == "property" else "Terms working"
        bar = "score bar high" if kind == "property" else "thresholds tight"
        return {
            "text": f"{lead} · {bar} · "
                    f"{totals['relevant_not_passed']} near misses",
            "severity": "warn",
        }
    return {"text": "Balanced", "severity": "good"}


@router.get("/hunts")
def list_hunts():
    """Every hunt with the metrics the list shows, in one query per aggregate."""
    session = get_session()
    try:
        items = session.execute(
            select(SearchItem).order_by(SearchItem.id)
        ).scalars().all()
        if not items:
            return []

        prefiltered = func.coalesce(Listing.eval_reasoning, "").like(PREFILTER_PREFIX)
        since = utc_now() - timedelta(days=7)

        rows = session.execute(
            select(
                Listing.search_item_id,
                func.count(Listing.id),
                func.sum(case((prefiltered, 1), else_=0)),
                func.sum(case((Listing.is_relevant.is_not(None), 1), else_=0)),
                func.sum(case((Listing.is_relevant == True, 1), else_=0)),
                func.sum(case((Listing.passed_filters == True, 1), else_=0)),
                func.sum(case(
                    ((Listing.is_relevant == True) & (Listing.passed_filters == False), 1),
                    else_=0)),
                func.sum(case((Listing.scraped_at >= since, 1), else_=0)),
                func.avg(Listing.value_factor),
            ).group_by(Listing.search_item_id)
        ).all()
        stats = {r[0]: r for r in rows}

        term_counts = dict(session.execute(
            select(SearchTermStat.search_item_id, func.count(SearchTermStat.id))
            .group_by(SearchTermStat.search_item_id)
        ).all())

        # "New" means the LAST scrape, not a rolling window: the question the
        # list answers is "did anything turn up just now", and a 7-day total
        # barely moves so it reads as a static number.
        last_runs = {}
        last_new = {}
        for item in items:
            run = session.execute(
                select(ScrapeRun)
                .where(ScrapeRun.search_item_id == item.id)
                .order_by(ScrapeRun.started_at.desc())
                .limit(1)
            ).scalar_one_or_none()
            if run is not None:
                last_runs[item.id] = run.started_at
                last_new[item.id] = run.listings_new or 0

        result = []
        for item in items:
            row = stats.get(item.id)
            totals = {
                "listings": int(row[1] or 0) if row else 0,
                "prefiltered": int(row[2] or 0) if row else 0,
                "judged": int(row[3] or 0) if row else 0,
                "relevant": int(row[4] or 0) if row else 0,
                "passed": int(row[5] or 0) if row else 0,
                "relevant_not_passed": int(row[6] or 0) if row else 0,
                "new_this_week": int(row[7] or 0) if row else 0,
            }
            last_run = last_runs.get(item.id)
            result.append({
                "new_last_run": last_new.get(item.id, 0),
                "id": item.id,
                "name": item.name,
                "kind": item.kind or "goods",
                "enabled": item.enabled,
                "marketplaces": item.platforms or [],
                "new": last_new.get(item.id, 0),
                "new_this_week": totals["new_this_week"],
                "relevant": totals["relevant"],
                "passed": totals["passed"],
                "terms": term_counts.get(item.id, 0),
                "pool": len(item.cached_search_terms or []),
                "median_factor": round(row[8], 2) if row and row[8] else None,
                "min_value_factor": item.min_value_factor,
                "last_run": last_run.isoformat() if last_run else None,
                "diagnosis": _diagnose(totals, item.enabled, item.kind or "goods"),
            })
        return result
    finally:
        session.close()


@router.get("/hunts/{hunt_id}/daily")
def hunt_daily(hunt_id: int, days: int = Query(14, ge=1, le=90)):
    """Listings per day for the Health chart.

    Grouped on `scraped_at`, not on scrape runs: runs are an implementation
    detail of the scheduler and their cadence changes, so a per-run chart moves
    when you retune the interval even though nothing about the market did.
    """
    session = get_session()
    try:
        since = utc_now() - timedelta(days=days)
        day = func.date(Listing.scraped_at)
        rows = session.execute(
            select(
                day,
                func.count(Listing.id),
                func.sum(case((Listing.is_relevant == True, 1), else_=0)),
                func.sum(case((Listing.passed_filters == True, 1), else_=0)),
            )
            .where(Listing.search_item_id == hunt_id, Listing.scraped_at >= since)
            .group_by(day)
            .order_by(day)
        ).all()

        found = {r[0]: r for r in rows}
        # Emit every day in the window, including empty ones -- a gap in the
        # chart is information ("nothing was scraped"), a missing bar is not.
        out = []
        for offset in range(days - 1, -1, -1):
            key = (utc_now() - timedelta(days=offset)).strftime("%Y-%m-%d")
            row = found.get(key)
            out.append({
                "day": key,
                "scraped": int(row[1] or 0) if row else 0,
                "relevant": int(row[2] or 0) if row else 0,
                "passed": int(row[3] or 0) if row else 0,
            })
        return {"days": out}
    finally:
        session.close()


class TriageAction(BaseModel):
    shortlisted: bool | None = None
    dismissed: bool | None = None
    # True: take a passed listing out of "passed" without hiding or deleting
    # it. False: undo that, restoring the model's pass.
    unpassed: bool | None = None


@router.post("/listings/{listing_id}/triage")
def triage_listing(listing_id: int, data: TriageAction):
    """Shortlist, dismiss or unpass a deal.

    Two separate booleans rather than one tri-state, because they are not
    opposites: dismissing something you already shortlisted is a real sequence,
    and "neither" is the starting state for everything.
    """
    session = get_session()
    try:
        listing = session.get(Listing, listing_id)
        if listing is None:
            return {"error": "Not found"}

        if data.shortlisted is not None:
            listing.shortlisted = data.shortlisted
            listing.shortlisted_at = utc_now() if data.shortlisted else None
            if data.shortlisted:
                listing.dismissed_at = None
        if data.dismissed is not None:
            listing.dismissed_at = utc_now() if data.dismissed else None
            if data.dismissed:
                listing.shortlisted = False
                listing.shortlisted_at = None
        if data.unpassed is True and listing.passed_filters:
            listing.passed_filters = False
            listing.unpassed_at = utc_now()
        elif data.unpassed is False and listing.unpassed_at is not None:
            # Only an unpass can be undone. A listing the model itself failed
            # is not promoted to passed from here.
            listing.passed_filters = True
            listing.unpassed_at = None

        session.commit()
        return {
            "id": listing.id,
            "shortlisted": bool(listing.shortlisted),
            "dismissed": listing.dismissed_at is not None,
            "passed": bool(listing.passed_filters),
            "unpassed": listing.unpassed_at is not None,
        }
    except Exception as e:
        session.rollback()
        return {"error": str(e)}
    finally:
        session.close()
