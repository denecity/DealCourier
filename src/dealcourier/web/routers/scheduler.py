"""Scheduler control and the action log."""

import logging
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import case, desc, func, select

from dealcourier import users
from dealcourier.db.engine import get_session
from dealcourier.db.models import ActionLog, Judgement, SearchItem
from dealcourier.scheduler import runner
from dealcourier.timeutil import utc_now
from dealcourier.web.auth import current_user_id, require_admin

logger = logging.getLogger("dealcourier.web.scheduler")

router = APIRouter(tags=["scheduler"])


class PauseUpdate(BaseModel):
    paused: bool


def _mine(session, user_id: int) -> set[int] | None:
    """The hunt ids this user may see in the log; None = all (the admin)."""
    if users.is_admin(user_id):
        return None
    return set(session.scalars(users.hunt_ids(user_id)))


@router.get("/scheduler/status")
def scheduler_status(user_id: int = Depends(current_user_id)):
    """Every connector's pacing state. Other users' queries are left out:
    a search term says what someone is looking for."""
    status = runner.get_scheduler_status()
    session = get_session()
    try:
        mine = _mine(session, user_id)
        names = dict(session.execute(select(SearchItem.id, SearchItem.name)).all())
    finally:
        session.close()
    for c in status["connectors"]:
        if mine is not None:
            for key in ("busy", "last"):
                if c[key] and c[key].get("hunt_id") not in mine:
                    c[key] = None
            c["shares"] = {h: n for h, n in c["shares"].items() if h in mine}
        c["shares"] = [{"hunt_id": h, "hunt": names.get(h, "(deleted)"), "actions": n}
                       for h, n in sorted(c["shares"].items())]
    return status


@router.put("/scheduler/paused", dependencies=[Depends(require_admin)])
def set_schedule_paused(data: PauseUpdate):
    return {"paused": runner.set_paused(data.paused)}


@router.post("/scheduler/trigger", dependencies=[Depends(require_admin)])
def trigger(connector: str | None = None):
    """Run now: every connector, or one."""
    return {"woken": runner.run_now(connector=connector)}


@router.put("/scheduler/connectors/{name}/paused", dependencies=[Depends(require_admin)])
def set_connector_paused(name: str, data: PauseUpdate):
    if name not in runner.CONNECTORS:
        raise HTTPException(404, "No such connector")
    runner.set_connector_paused(name, data.paused)
    return {"name": name, "paused": data.paused}


@router.post("/scheduler/hunts/{hunt_id}/run")
def run_hunt_now(hunt_id: int, user_id: int = Depends(current_user_id)):
    """Ask every connector this hunt uses to serve it next."""
    session = get_session()
    try:
        hunt = users.own_hunt(session, user_id, hunt_id)
        if hunt is None:
            raise HTTPException(404, "Not found")
        return {"woken": runner.run_now(hunt=hunt)}
    finally:
        session.close()


@router.get("/actions")
def list_actions(limit: int = Query(50, ge=1, le=500), connector: str | None = None,
                 hunt_id: int | None = None, user_id: int = Depends(current_user_id)):
    """The latest actions, per connector the last 24 hours in sum, and the
    AI calls of the last 7 days per day and model (the spend)."""
    session = get_session()
    try:
        mine = _mine(session, user_id)
        scope = [ActionLog.hunt_id.in_(mine)] if mine is not None else []
        if connector:
            scope.append(ActionLog.connector == connector)
        if hunt_id is not None:
            scope.append(ActionLog.hunt_id == hunt_id)
        names = dict(session.execute(select(SearchItem.id, SearchItem.name)).all())
        rows = session.scalars(select(ActionLog).where(*scope)
                               .order_by(desc(ActionLog.id)).limit(limit)).all()
        day = session.execute(
            select(ActionLog.connector, func.count(), func.sum(case((ActionLog.result == "error", 1), else_=0)),
                   func.sum(ActionLog.found), func.sum(ActionLog.new), func.avg(ActionLog.duration_ms))
            .where(*scope, ActionLog.at >= utc_now() - timedelta(hours=24))
            .group_by(ActionLog.connector).order_by(ActionLog.connector)).all()
        j, day_of = Judgement, func.date(Judgement.at)
        ai = session.execute(
            select(day_of, j.model, func.count(), func.sum(j.cost_usd))
            .where(*([j.hunt_id.in_(mine)] if mine is not None else []), j.model.is_not(None),
                   j.at >= utc_now() - timedelta(days=7))
            .group_by(day_of, j.model).order_by(day_of)).all()
        return {
            "ai_7d": [{"day": d, "model": m, "calls": n, "cost_usd": c} for d, m, n, c in ai],
            "actions": [{"id": a.id, "at": a.at.isoformat(), "connector": a.connector, "hunt_id": a.hunt_id,
                         "hunt": names.get(a.hunt_id) if a.hunt_id else None, "action": a.action,
                         "query": a.query, "duration_ms": a.duration_ms, "result": a.result,
                         "error_class": a.error_class, "found": a.found, "new": a.new} for a in rows],
            "last_24h": [{"connector": c, "actions": n, "errors": int(e or 0), "found": int(f or 0),
                          "new": int(nw or 0), "avg_ms": round(ms or 0)} for c, n, e, f, nw, ms in day],
        }
    finally:
        session.close()


@router.get("/actions/{action_id}")
def get_action(action_id: int, user_id: int = Depends(current_user_id)):
    """One run in detail: the listings it brought in with what each hunt made
    of them, and (for the admin, whose log names everyone's hunts) its log."""
    from datetime import timezone

    from dealcourier.db import hunts
    from dealcourier.db.models import Listing
    from dealcourier.web.routers.logs import run_lines

    session = get_session()
    try:
        a = session.get(ActionLog, action_id)
        mine = _mine(session, user_id)
        if a is None or (mine is not None and a.hunt_id not in mine):
            return {"error": "Not found"}
        names = dict(session.execute(select(SearchItem.id, SearchItem.name)).all())
        pairs = [(h, i) for h, i in a.listings or [] if h in names and (mine is None or h in mine)]
        shared = {l.id: l for l in session.scalars(select(Listing).where(Listing.id.in_([i for _, i in pairs])))}
        listings = []
        for h, i in pairs:
            t = hunts.table(session.connection(), h)
            row = session.execute(select(t.c.state, t.c.reject_reason, t.c.rejected_by, t.c.rank)
                                  .where(t.c.listing_id == i)).first() if t is not None else None
            l = shared.get(i)
            if row is None or l is None:
                continue
            listings.append({"hunt_id": h, "hunt": names[h], "id": i, "title": l.title, "url": l.url,
                             "price": l.price, "currency": l.currency, "state": row.state,
                             "reject_reason": row.reject_reason, "rejected_by": row.rejected_by,
                             "rank": row.rank})
        log = None
        if mine is None:
            def local(dt):   # the log file is written in local time
                return dt.replace(tzinfo=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")

            log = run_lines(local(a.at - timedelta(milliseconds=a.duration_ms, seconds=2)),
                            local(a.at + timedelta(seconds=2)), f"conn-{a.connector}",
                            {i for _, i in pairs}, local(a.at + timedelta(hours=6)))
        return {"id": a.id, "listings": listings, "log": log}
    finally:
        session.close()
