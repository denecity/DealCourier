"""Schedule management API."""

import logging

from fastapi import APIRouter, Query
from pydantic import BaseModel
from sqlalchemy import desc, func, select

from dealcourier.db.engine import get_session
from dealcourier.db.models import ScrapeRun, ScrapeRunPlatform, SearchItem
from dealcourier.scheduler.runner import (
    get_scheduler_status,
    set_paused,
    trigger_scrape_now,
    update_scrape_interval,
)

logger = logging.getLogger("dealcourier.web.scheduler")

router = APIRouter(tags=["scheduler"])


class IntervalUpdate(BaseModel):
    minutes: int


class PauseUpdate(BaseModel):
    paused: bool


@router.get("/scheduler/status")
def scheduler_status():
    return get_scheduler_status()


@router.post("/scheduler/trigger")
def trigger_scrape():
    trigger_scrape_now()
    return {"status": "triggered"}


@router.put("/scheduler/interval")
def set_interval(data: IntervalUpdate):
    """Change the cadence, reporting what actually took effect.

    Reads the interval back off the live trigger rather than echoing the
    request. This endpoint used to answer `{"status": "updated"}` unconditionally
    while the persist step swallowed its own errors, so a setting that never
    saved looked exactly like one that did.
    """
    try:
        applied = update_scrape_interval(data.minutes)
    except (ValueError, RuntimeError) as e:
        return {"error": str(e)}
    except Exception as e:
        logger.error(f"Failed to update interval: {e}")
        return {"error": f"Could not save the interval: {e}"}
    return {"status": "updated", "minutes": applied}


@router.put("/scheduler/paused")
def set_schedule_paused(data: PauseUpdate):
    try:
        paused = set_paused(data.paused)
    except Exception as e:
        logger.error(f"Failed to change paused state: {e}")
        return {"error": str(e)}
    return {"paused": paused}


def _run_to_dict(run: ScrapeRun, names: dict[int, str]) -> dict:
    return {
        "id": run.id,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "status": run.status,
        "search_item_id": run.search_item_id,
        # Resolved here so the table can name the hunt. The id was always
        # returned and never shown, which made runs from different hunts
        # indistinguishable in the list.
        "search_item": names.get(run.search_item_id) or "(deleted)",
        "listings_found": run.listings_found,
        "listings_new": run.listings_new,
        "listings_evaluated": run.listings_evaluated,
        "listings_passed": run.listings_passed,
        "notifications_sent": run.notifications_sent,
        "error_message": run.error_message,
    }


def _platforms_for(session, run_ids: list[int]) -> dict[int, list[dict]]:
    """Per-marketplace rows for several runs in one query, not one per run."""
    if not run_ids:
        return {}
    rows = session.execute(
        select(ScrapeRunPlatform)
        .where(ScrapeRunPlatform.scrape_run_id.in_(run_ids))
        .order_by(ScrapeRunPlatform.platform)
    ).scalars().all()
    grouped: dict[int, list[dict]] = {}
    for row in rows:
        grouped.setdefault(row.scrape_run_id, []).append({
            "platform": row.platform,
            "terms_queried": row.terms_queried,
            "terms_available": row.terms_available,
            "listings_found": row.listings_found,
            "listings_new": row.listings_new,
            "listings_relevant": row.listings_relevant,
            "listings_passed": row.listings_passed,
            "seconds": row.seconds,
            "error_message": row.error_message,
        })
    return grouped


@router.get("/scrape-runs")
def list_scrape_runs(
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    search_item_id: int | None = None,
):
    session = get_session()
    try:
        query = select(ScrapeRun)
        count_query = select(func.count(ScrapeRun.id))
        if search_item_id is not None:
            query = query.where(ScrapeRun.search_item_id == search_item_id)
            count_query = count_query.where(ScrapeRun.search_item_id == search_item_id)

        total = session.execute(count_query).scalar() or 0
        runs = session.execute(
            query.order_by(desc(ScrapeRun.started_at))
            .offset((page - 1) * per_page)
            .limit(per_page)
        ).scalars().all()

        names = {
            i.id: i.name for i in session.execute(select(SearchItem)).scalars().all()
        }
        platforms = _platforms_for(session, [r.id for r in runs])

        payload = []
        for run in runs:
            data = _run_to_dict(run, names)
            data["platforms"] = platforms.get(run.id, [])
            payload.append(data)

        return {
            "total": total,
            "page": page,
            "per_page": per_page,
            "runs": payload,
            "summary": _summary(session, search_item_id),
        }
    finally:
        session.close()


def _summary(session, search_item_id: int | None) -> dict:
    """Headline numbers over the last 50 runs.

    Bounded rather than all-time: the question worth answering is "is this
    healthy now", and a failure from last month should not drag the success
    rate down forever.
    """
    query = select(ScrapeRun).order_by(desc(ScrapeRun.started_at)).limit(50)
    if search_item_id is not None:
        query = query.where(ScrapeRun.search_item_id == search_item_id)
    runs = session.execute(query).scalars().all()
    if not runs:
        return {"runs": 0}

    durations = sorted(
        (r.finished_at - r.started_at).total_seconds()
        for r in runs if r.finished_at and r.started_at
    )
    completed = sum(1 for r in runs if r.status == "completed")
    return {
        "runs": len(runs),
        "completed": completed,
        "failed": sum(1 for r in runs if r.status == "failed"),
        "interrupted": sum(1 for r in runs if r.status == "interrupted"),
        "success_rate": round(completed / len(runs), 4),
        "median_seconds": round(durations[len(durations) // 2]) if durations else None,
        "new_listings": sum(r.listings_new or 0 for r in runs),
        "passed": sum(r.listings_passed or 0 for r in runs),
        "notified": sum(r.notifications_sent or 0 for r in runs),
    }


@router.get("/scrape-runs/{run_id}")
def get_scrape_run(run_id: int):
    session = get_session()
    try:
        run = session.get(ScrapeRun, run_id)
        if run is None:
            return {"error": "Not found"}
        names = {
            i.id: i.name for i in session.execute(select(SearchItem)).scalars().all()
        }
        data = _run_to_dict(run, names)
        data["platforms"] = _platforms_for(session, [run.id]).get(run.id, [])
        return data
    finally:
        session.close()
