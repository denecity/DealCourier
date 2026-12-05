"""A hunt's workspace: start-screen cards, its listings (Inbox, Map,
Shortlist), one listing in detail, triage, and the Pipeline tab's numbers.

One router for every hunt (D4). What a row shows and what can be filtered
comes from the hunt's own table (D7): every number, yes/no and choice column
it has, plus the listing facts its metrics read off the shared listing, named
and formatted as its metrics say (pipeline/metrics). The list never asks what
kind of hunt it is.
"""

import calendar
import re
from datetime import timedelta

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel
from sqlalchemy import JSON, Boolean, DateTime, Float, Integer, and_, case, desc, func, or_, select

from dealcourier import analytics, geo, pipeline, users
from dealcourier.db import hunts
from dealcourier.db.engine import get_session
from dealcourier.db.models import ActionLog, EvaluationLabel, Event, Judgement, Listing, SearchItem, TriageLog
from dealcourier.pipeline import config, decide, metrics
from dealcourier.pipeline.components import minutes_column
from dealcourier.timeutil import utc_now
from dealcourier.web.auth import current_user_id

router = APIRouter(tags=["hunts"])
L = Listing.__table__

# Hunt columns that are bookkeeping or prose, not something to show as a
# number on a row or filter by.
INTERNAL = {"listing_id", "state", "matched_at", "seen_at", "shortlisted_at", "unpassed_at",
            "dismissed_at", "notified_at", "pipeline_version", "reject_reason", "rejected_by",
            "stage", "search_term", "eval_reasoning", "relevance_reason"}
LABELS = {"rank": "Rank", "percentile": "Percentile", "rarity_days": "One in", "value_factor": "Value",
          "estimated_value": "Fair value", "distance_km": "Distance", "confidence": "Confidence",
          "price": "Price", "living_area_m2": "Area", "market_percentile": "Market percentile",
          "is_relevant": "Relevant", "rating_overall": "Overall"}
UNITS = {"distance_km": "km", "living_area_m2": "m²", "value_factor": "×", "rarity_days": "days",
         "percentile": "%", "market_percentile": "%"}
MONEY = {"price", "estimated_value", "expected_price", "market_median"}
# What a row shows when the hunt has not chosen (config["display"]).
DISPLAY = ["rank", "value_factor", "*_min", "distance_km", "rooms", "living_area_m2", "rarity_days"]
# missed: tried for it and did not get it. Stays on the board, but loses its
# star elsewhere, as a dismissal would, without saying it was not wanted.
STAGES = ("contacted", "viewing", "applied", "done", "missed")
LABEL_FILTERS = ("good", "bad", "maybe", "unrated")


def thumb():
    return func.coalesce(func.json_extract(L.c.attributes, "$.thumbnail"), func.json_extract(L.c.images, "$[0]"))


def _hunt(session, user_id: int, hunt_id: int) -> SearchItem:
    hunt = users.own_hunt(session, user_id, hunt_id)
    if hunt is None:
        raise LookupError
    return hunt


def scoped(fn):
    """Run with a session and the caller's hunt; someone else's is Not found."""
    def wrapper(hunt_id: int, *args, user_id: int, **kwargs):
        session = get_session()
        try:
            return fn(session, _hunt(session, user_id, hunt_id), *args, **kwargs)
        except LookupError:
            return {"error": "Not found"}
        finally:
            session.close()
    return wrapper


def fields(hunt, t) -> dict[str, dict]:
    """Every column a row can show or be filtered by: name -> {expr, type,
    label, unit, decimals}. Hidden columns are left out (they stay queryable
    in SQL)."""
    places = {minutes_column(a.label): a.label
              for a in (config.Criteria.from_item(hunt).anchors if hunt.property_criteria else [])}
    hidden = set((hunt.config or {}).get("hidden_columns") or [])
    found = metrics.of(hunt)
    out = {"price": {"expr": L.c.price, "type": "number"}}
    # Listing facts a metric reads as they are (rooms, a furnished flag).
    for m in found:
        listed = m["formula"] == m["name"] or (m["ask"] and "listing" in m["sources"])
        if listed and m["type"] in ("number", "bool") and m["name"] not in t.c and m["name"] not in L.c:
            out[m["name"]] = {"expr": func.json_extract(L.c.attributes, f"$.{m['name']}"), "type": m["type"]}
    for c in t.c:
        if c.name in INTERNAL or c.name in hidden or c.name in out or isinstance(c.type, (JSON, DateTime)):
            continue
        kind = ("bool" if isinstance(c.type, Boolean) else
                "number" if isinstance(c.type, (Integer, Float)) else "text")
        out[c.name] = {"expr": c, "type": kind}
    for name, f in out.items():
        f["label"] = places.get(name) or LABELS.get(name) or \
            name.removeprefix("rating_").removesuffix("_min").replace("_", " ").capitalize()
        f["unit"] = "money" if name in MONEY else "min" if name.endswith("_min") else UNITS.get(name)
        f["decimals"] = None
    for m in found:
        f = out.get(metrics.column(m) or m["name"])
        if f is not None:
            f.update(label=m["label"], unit=m["unit"] or f["unit"], decimals=m["decimals"])
    return out


def display(hunt, available) -> list[str]:
    """The columns a row shows: the hunt's choice, else the defaults with its
    pinned metrics."""
    chosen = (hunt.config or {}).get("display")
    if chosen:
        return [c for c in chosen if c in available]
    pinned = [metrics.column(m) or m["name"] for m in metrics.of(hunt) if m["pin"]]
    return list(dict.fromkeys([n for n in pinned if n in available] + [
        n for want in DISPLAY for n in available if n == want or (want == "*_min" and n.endswith("_min"))]))


def latest_label(hunt_id: int):
    """listing_id -> its latest label (good | bad | maybe), as a subquery."""
    lab = EvaluationLabel
    newest = select(func.max(lab.id)).where(lab.hunt_id == hunt_id).group_by(lab.listing_id)
    return select(lab.listing_id, lab.label).where(lab.id.in_(newest)).subquery()


def _query(session, hunt, request: Request | None = None, show=(), q=None, unseen=False):
    """The hunt's rows joined to their listings, filtered as the workspace asks:
    `show` picks states (default the Inbox: passes not dismissed), `q` searches
    text, and min.<col>, max.<col>, is.<col> filter any field."""
    t = hunts.table(session.connection(), hunt.id)
    f = fields(hunt, t)
    where = []
    states = {"passed": t.c.state == "passed", "new": t.c.state == "new",
              "failed": and_(t.c.state == "failed", t.c.unpassed_at.is_(None)),
              "rejected": t.c.state == "rejected", "unpassed": t.c.unpassed_at.is_not(None),
              "shortlisted": t.c.shortlisted_at.is_not(None), "dismissed": t.c.dismissed_at.is_not(None),
              "near": and_(t.c.rejected_by == "decide", t.c.reject_reason.like("rank %"))}
    show = [s for s in show if s in states] or ["passed"]
    where.append(or_(*[states[s] for s in show]))
    if "dismissed" not in show:
        where.append(t.c.dismissed_at.is_(None))
    if unseen:
        where.append(t.c.seen_at.is_(None))
    if q:
        needle = f"%{q.strip()}%"
        where.append(or_(L.c.title.ilike(needle), L.c.text.ilike(needle), L.c.place.ilike(needle),
                         L.c.postcode.ilike(needle)))
    for key, value in (request.query_params.items() if request else []):
        op, _, name = key.partition(".")
        if name not in f or value == "" or op not in ("min", "max", "is"):
            continue
        expr = f[name]["expr"]
        if op == "is":
            where.append(expr == ({"true": True, "false": False}.get(value, value)))
        else:
            try:
                number = float(value)
            except ValueError:
                continue
            where.append(expr >= number if op == "min" else expr <= number)
    return t, f, where


def _row(r, f, names) -> dict:
    return {"id": r.listing_id, "title": r.title, "url": r.url, "source": r.source, "price": r.price,
            "currency": r.currency, "price_period": r.price_period, "place": r.place,
            "postcode": r.postcode, "lat": r.lat, "lon": r.lon, "geo_precision": r.geo_precision,
            "status": r.status, "image": r.image, "matched_at": r.matched_at, "state": r.state,
            "reject_reason": r.reject_reason, "seen": r.seen_at is not None,
            "shortlisted": r.shortlisted_at is not None, "dismissed": r.dismissed_at is not None,
            "unpassed": r.unpassed_at is not None, "stage": r.stage, "listed_at": r.listed_at,
            "auction_end_at": r.auction_end_at, "label": r.label, **{n: r._mapping[n] for n in names}}


@router.get("/hunts/{hunt_id}/items")
def list_items(hunt_id: int, request: Request, show: list[str] = Query([]), q: str | None = None,
               unseen: bool = False, label: list[str] = Query([]), sort: str = "matched_at", dir: str = "desc",
               limit: int = Query(100, ge=1, le=500), offset: int = 0, points: bool = False,
               user_id: int = Depends(current_user_id)):
    """A page of the hunt's listings with the columns to show them by; with
    `points`, every match as a map point instead, plus the map's layers.
    `label` keeps listings whose latest label is one of good, bad, maybe or
    unrated (none yet)."""
    return _items(hunt_id, request, show, q, unseen, label, sort, dir, limit, offset, points, user_id=user_id)


@scoped
def _items(session, hunt, request, show, q, unseen, label, sort, dir, limit, offset, points):
    t, f, where = _query(session, hunt, request, show, q, unseen)
    lab = latest_label(hunt.id)
    wanted = [x for x in label if x in LABEL_FILTERS]
    if wanted:
        where.append(or_(*[lab.c.label.is_(None) if x == "unrated" else lab.c.label == x for x in wanted]))
    base = select().select_from(t.join(L, L.c.id == t.c.listing_id)
                                .outerjoin(lab, lab.c.listing_id == t.c.listing_id)).where(*where)
    if points:
        rows = session.execute(base.add_columns(
            t.c.listing_id, L.c.lat, L.c.lon, L.c.geo_precision, L.c.price, L.c.currency, L.c.title,
            t.c.rank, t.c.state, t.c.shortlisted_at.is_not(None), t.c.stage).where(L.c.lat.is_not(None))
            .order_by(t.c.rank.is_not(None), t.c.rank).limit(5000)).all()   # best drawn last, on top
        countries = session.scalars(select(L.c.country).distinct().select_from(
            t.join(L, L.c.id == t.c.listing_id)))
        criteria = config.Criteria.from_item(hunt) if hunt.property_criteria else None
        return {"points": [list(r) for r in rows], "layers": geo.map_layers(list(countries)),
                "areas": [vars(a) for a in criteria.areas] if criteria else [],
                "anchors": [vars(a) for a in criteria.anchors] if criteria else []}
    names = [n for n in f if n not in ("price",)]
    order = f[sort]["expr"] if sort in f else t.c.matched_at
    total = session.scalar(base.add_columns(func.count()))
    attr = lambda key: func.json_extract(L.c.attributes, f"$.{key}")
    rows = session.execute(base.add_columns(
        *[c for c in L.c if c.name not in ("text", "images", "attributes", "id")], *[t.c[c] for c in (
            "listing_id", "matched_at", "state", "reject_reason", "seen_at", "shortlisted_at",
            "dismissed_at", "unpassed_at", "stage")],
        thumb().label("image"), lab.c.label.label("label"),
        attr("listed_at").label("listed_at"), attr("auction_end_at").label("auction_end_at"),
        *[f[n]["expr"].label(n) for n in names])
        .order_by(order.is_(None), order.asc() if dir == "asc" else order.desc(), desc(t.c.listing_id))
        .offset(offset).limit(limit)).all()
    return {"total": total, "display": display(hunt, f),
            "columns": [{"name": n, **{k: v for k, v in m.items() if k != "expr"}} for n, m in f.items()],
            "rows": [_row(r, f, names) for r in rows]}


@router.get("/hunts/{hunt_id}/items/{listing_id}")
def get_item(hunt_id: int, listing_id: int, user_id: int = Depends(current_user_id)):
    """One listing in full: the listing, the hunt's row, its history, its
    other sources, the latest judgements (the "why") and the triage notes."""
    return _item(hunt_id, listing_id, user_id=user_id)


@scoped
def _item(session, hunt, listing_id):
    t = hunts.table(session.connection(), hunt.id)
    row = session.execute(select(t).where(t.c.listing_id == listing_id)).mappings().first()
    listing = session.get(Listing, listing_id)
    if row is None or listing is None:
        return {"error": "Not found"}
    members = [] if listing.entity_id is None else session.scalars(select(Listing).where(
        Listing.entity_id == listing.entity_id, Listing.id != listing.id)).all()
    judged = session.scalars(select(Judgement).where(
        Judgement.hunt_id == hunt.id, Judgement.listing_id == listing_id)
        .order_by(desc(Judgement.id)).limit(3)).all()
    notes = session.scalars(select(TriageLog).where(
        TriageLog.hunt_id == hunt.id, TriageLog.listing_id == listing_id).order_by(TriageLog.id)).all()
    events = session.scalars(select(Event).where(Event.listing_id == listing_id).order_by(Event.at)).all()
    item = hunts.load(session, hunt.id, listing_id)
    return {
        "listing": {c.name: getattr(listing, c.key) for c in Listing.__table__.c},
        "row": dict(row),
        "columns": [{"name": n, **{k: v for k, v in m.items() if k != "expr"}}
                    for n, m in fields(hunt, t).items()],
        # Computed now, so a formula edited since shows at once.
        "metrics": metrics.card(item, hunt),
        "events": [{"at": e.at, "type": e.type, "detail": e.detail} for e in events],
        "also": [{"id": m.id, "source": m.source, "url": m.url, "price": m.price,
                  "currency": m.currency} for m in members],
        "judgements": [{"at": j.at, "model": j.model, "version": j.pipeline_version,
                        "outputs": j.outputs, "ms": j.duration_ms} for j in judged],
        "log": [{"at": n.at, "action": n.action, "note": n.note} for n in notes],
        # Was it actually wanted (analytics.add_label): good | bad | maybe,
        # with the reasons tagged; the tags offered first come from its gates.
        "label": analytics.latest_labels(session, hunt.id).get(listing_id),
        "tag_suggestions": analytics.tag_suggestions(hunt),
    }


class FormulaPreview(BaseModel):
    formula: str
    type: str = "number"


@router.post("/hunts/{hunt_id}/metrics/preview")
def preview_formula(hunt_id: int, data: FormulaPreview, user_id: int = Depends(current_user_id)):
    """A formula tried on the hunt's latest listings while it is written, and
    the names it can read."""
    return _preview(hunt_id, data, user_id=user_id)


@scoped
def _preview(session, hunt, data):
    t = hunts.table(session.connection(), hunt.id)
    ids = session.scalars(select(t.c.listing_id).order_by(desc(t.c.matched_at)).limit(200)).all()
    attributes = set()
    for (found,) in session.execute(select(L.c.attributes).where(L.c.id.in_(ids))):
        attributes |= {k for k, v in (found or {}).items() if not isinstance(v, (dict, list))}
    names = sorted(({c.name for c in L.c} | {c.name for c in t.c} | attributes)
                   - {"listing_id", "attributes", "images", "text", "url"} - set(INTERNAL))
    out = {"names": names, "functions": sorted(metrics.FUNCTIONS)}
    try:
        metrics.parse(data.formula)
    except metrics.MetricError as e:
        return {**out, "error": str(e)}
    env, kind = metrics.Env.of(hunt), data.type if data.type in metrics.TYPES else "number"
    m = {"type": kind, "formula": data.formula}
    rows = []
    for listing_id in ids[:8]:
        item = hunts.load(session, hunt.id, listing_id)
        if item is not None:
            rows.append({"id": listing_id, "title": item.title,
                         "value": metrics.coerce(m, metrics.evaluate(data.formula, item, env))})
    return {**out, "rows": rows}


@router.post("/hunts/{hunt_id}/items/{listing_id}/rejudge")
def rejudge_one(hunt_id: int, listing_id: int, user_id: int = Depends(current_user_id)):
    """Judge one listing again under the hunt's current settings (D10)."""
    pairs = _rejudge(hunt_id, listing_id, user_id=user_id)
    if isinstance(pairs, dict):
        return pairs
    pipeline.submit(pairs)
    return {"status": "queued", "count": len(pairs)}


@scoped
def _rejudge(session, hunt, listing_id):
    return decide.rejudge_all(session, hunt.id, [listing_id])


class LabelAction(BaseModel):
    label: str                    # good | bad | maybe
    reason: str | None = None
    tags: list[str] | None = None


@router.post("/hunts/{hunt_id}/items/{listing_id}/label")
def label_item(hunt_id: int, listing_id: int, data: LabelAction, user_id: int = Depends(current_user_id)):
    """One tap on an alert: was it wanted? Feeds precision in the stats and
    the calibration suggestion (analytics)."""
    return _label(hunt_id, listing_id, data, user_id=user_id)


@scoped
def _label(session, hunt, listing_id, data):
    try:
        return analytics.add_label(session, hunt, listing_id, data.label, data.reason, data.tags,
                                   hunt.owner_id, "app")
    except analytics.AnalyticsError as e:
        return {"error": str(e)}


class TriageAction(BaseModel):
    shortlisted: bool | None = None
    dismissed: bool | None = None
    # True: take a passed listing out of "passed" without hiding or deleting
    # it. False: undo that, restoring the model's pass.
    unpassed: bool | None = None
    seen: bool | None = None
    stage: str | None = None      # a Shortlist board column, "" to clear
    note: str | None = None


@router.post("/listings/{listing_id}/triage")
def triage_listing(listing_id: int, data: TriageAction, hunt_id: int | None = None,
                   user_id: int = Depends(current_user_id)):
    """Shortlist, dismiss, unpass, mark seen, move on the board or add a note,
    in `hunt_id` or else in every one of your hunts that has it. Each action
    is kept in the triage log (D6).

    Shortlisting and dismissing are not opposites: dismissing something you
    already shortlisted is a real sequence, and "neither" is where all start.
    """
    session = get_session()
    try:
        found = users.own_items(session, user_id, listing_id, hunt_id)
        if not found:
            return {"error": "Not found"}
        if data.stage and data.stage not in STAGES:
            return {"error": f"stage must be one of {', '.join(STAGES)}"}
        now = utc_now()
        for listing in found:
            actions = []
            if data.shortlisted is not None:
                listing.shortlisted_at = now if data.shortlisted else None
                if data.shortlisted:
                    listing.dismissed_at = None
                actions.append("shortlist" if data.shortlisted else "unshortlist")
            if data.dismissed is not None:
                listing.dismissed_at = now if data.dismissed else None
                if data.dismissed:
                    listing.shortlisted_at = None
                actions.append("dismiss" if data.dismissed else "undismiss")
            if data.unpassed is True and listing.state == "passed":
                listing.state, listing.unpassed_at = "failed", now
                actions.append("unpass")
            elif data.unpassed is False and listing.unpassed_at is not None:
                # Only an unpass can be undone. A listing the model itself
                # failed is not promoted to passed from here.
                listing.state, listing.unpassed_at = "passed", None
                actions.append("repass")
            if data.seen is not None:
                listing.seen_at = now if data.seen else None
            if data.stage is not None:
                listing.stage = data.stage or None
                actions.append(f"stage {data.stage}" if data.stage else "unstage")
            if data.note:
                actions.append("note")
            session.add_all([TriageLog(hunt_id=listing.hunt_id, listing_id=listing_id, user_id=user_id,
                                       at=now, action=a, note=data.note if a == "note" else None)
                             for a in actions])
            listing.commit()
        listing = found[0]
        return {"id": listing.id, "shortlisted": listing.shortlisted_at is not None,
                "dismissed": listing.dismissed_at is not None, "passed": listing.state == "passed",
                "unpassed": listing.unpassed_at is not None, "seen": listing.seen_at is not None,
                "stage": listing.stage, "state": listing.state}
    except Exception as e:
        session.rollback()
        return {"error": str(e)}
    finally:
        session.close()


# ─── Start screen ──────────────────────────────────────────────────

def _health(hunt, week: dict, last_run) -> dict:
    """One sentence saying how the hunt is doing, and a severity (mint fine,
    peach tune it, rose broken, dim not running)."""
    if not hunt.enabled:
        return {"text": "Paused", "severity": "idle"}
    if last_run is None or last_run < utc_now() - timedelta(hours=24):
        return {"text": "Not searched in the last day: check its sources", "severity": "bad"}
    if not week["matched"]:
        return {"text": "Nothing found in 7 days", "severity": "warn"}
    if week["relevant_known"] >= 10 and week["relevant"] / week["relevant_known"] < 0.3:
        return {"text": f"{100 - round(100 * week['relevant'] / week['relevant_known'])}% of finds "
                        "are not what is hunted: refine the search", "severity": "bad"}
    if week["judged"] and not week["passed"]:
        return {"text": "Nothing passed in 7 days: the bar may be too high", "severity": "warn"}
    return {"text": f"{week['passed'] / 7:.1f} passes a day", "severity": "good"}


@router.get("/hunts")
def list_hunts(user_id: int = Depends(current_user_id)):
    """Your hunts as start-screen cards: unseen passes, the best of them,
    passes in the last 24 hours, and health."""
    session = get_session()
    try:
        items = session.scalars(select(SearchItem).where(SearchItem.id.in_(users.hunt_ids(user_id)))
                                .order_by(SearchItem.id)).all()
        last_runs = dict(session.execute(
            select(ActionLog.hunt_id, func.max(ActionLog.at))
            .where(ActionLog.hunt_id.in_([i.id for i in items])).group_by(ActionLog.hunt_id)).all())
        now = utc_now()
        out = []
        for hunt in items:
            t = hunts.table(session.connection(), hunt.id)
            fresh = and_(t.c.state == "passed", t.c.seen_at.is_(None), t.c.dismissed_at.is_(None))
            in_week = t.c.matched_at >= now - timedelta(days=7)
            count = lambda cond: func.sum(case((cond, 1), else_=0))
            stats = session.execute(select(
                count(fresh), count(and_(t.c.state == "passed", t.c.matched_at >= now - timedelta(hours=24))),
                count(in_week), count(and_(in_week, t.c.state.in_(("passed", "failed")))),
                count(and_(in_week, t.c.state == "passed")),
                count(and_(in_week, t.c.is_relevant.is_not(None))), count(and_(in_week, t.c.is_relevant)),
            )).one()
            unseen, today, *week = (int(v or 0) for v in stats)
            best = session.execute(select(L.c.id, L.c.title, L.c.price, L.c.currency, L.c.price_period,
                                          t.c.rank, thumb())
                                   .join_from(t, L, L.c.id == t.c.listing_id).where(fresh)
                                   .order_by(t.c.rank.is_(None), desc(t.c.rank)).limit(1)).first()
            week = dict(zip(("matched", "judged", "passed", "relevant_known", "relevant"), week))
            day = func.date(t.c.matched_at)
            per_day = {d: (m, int(p or 0)) for d, m, p in session.execute(
                select(day, func.count(), count(t.c.state == "passed"))
                .where(t.c.matched_at >= now - timedelta(days=14)).group_by(day))}
            last = last_runs.get(hunt.id)
            out.append({
                "id": hunt.id, "name": hunt.name, "enabled": hunt.enabled, "sources": hunt.platforms or [],
                "unseen": unseen, "passes_today": today, "week": week,
                # Oldest first: [matched, passed] per day, for the row's trend.
                "trend": [per_day.get((now - timedelta(days=back)).strftime("%Y-%m-%d"), (0, 0))
                          for back in range(13, -1, -1)],
                "last_run": last.isoformat() if last else None, "health": _health(hunt, week, last),
                "best": dict(zip(("id", "title", "price", "currency", "price_period", "rank", "image"),
                                 best)) if best else None,
            })
        return out
    finally:
        session.close()


# ─── Pipeline tab ──────────────────────────────────────────────────

@router.get("/hunts/{hunt_id}/pipeline")
def pipeline_stats(hunt_id: int, days: int = Query(7, ge=1, le=90),
                   user_id: int = Depends(current_user_id)):
    """Per component, over the listings matched in the last `days`: how many
    reached it, filled its columns, or stopped there and why; the AI calls
    and their cost. Matches and passes over time are the Analytics tab's."""
    return _pipeline(hunt_id, days, user_id=user_id)


@scoped
def _pipeline(session, hunt, days):
    ctx = pipeline.context(session, hunt.id)
    t = hunts.table(session.connection(), hunt.id)
    now = utc_now()
    window = t.c.matched_at >= now - timedelta(days=days)
    count = lambda *cond: session.scalar(select(func.count()).select_from(t).where(window, *cond)) or 0
    stops: dict = {}
    for by, reason, n in session.execute(select(t.c.rejected_by, t.c.reject_reason, func.count()).where(
            window, t.c.state.in_(("rejected", "failed")), t.c.unpassed_at.is_(None))
            .group_by(t.c.rejected_by, t.c.reject_reason)):
        # "price 1800 above 1500" and "price 2100 above 1500" are one reason.
        key = re.sub(r"\d+(?:\.\d+)?", "#", reason or "unknown")
        stops.setdefault(by, {}).setdefault(key, 0)
        stops[by][key] += n
    reached, cards = count(), []
    for step in ctx.steps:
        cols = [c for c in step.columns(ctx) if c in t.c and c not in INTERNAL and c != "eval_reasoning"]
        stopped = stops.pop(step.name, {})
        cards.append({"name": step.name, "cost": step.cost, "produces": cols, "reached": reached,
                      "filled": count(or_(*[t.c[c].is_not(None) for c in cols])) if cols else None,
                      "stopped": sum(stopped.values()),
                      "reasons": sorted(stopped.items(), key=lambda kv: -kv[1])[:6]})
        reached -= sum(stopped.values())
    j = Judgement
    calls, cost, ms = session.execute(select(func.count(), func.sum(j.cost_usd), func.avg(j.duration_ms)).where(
        j.hunt_id == hunt.id, j.model.is_not(None), j.at >= now - timedelta(days=days))).one()
    return {
        "days": days, "matched": count(), "passed": count(t.c.state == "passed"),
        "pending": count(t.c.state == "new"), "components": cards,
        "unrecorded": sum(sum(r.values()) for r in stops.values()),
        "ai": {"calls": calls, "cost_usd": cost, "avg_ms": round(ms or 0)},
    }


# ─── Analytics tab ─────────────────────────────────────────────────

ROW_FIELDS = ("at", "source", "state", "by", "reason", "rank", "price", "relevant", "seen", "shortlisted",
              "dismissed", "notified", "unpassed", "term", "label")


@router.get("/hunts/{hunt_id}/analytics")
def analytics_data(hunt_id: int, days: int = Query(365, ge=1, le=730), user_id: int = Depends(current_user_id)):
    """Every listing matched in the last `days` (a year: in practice the
    hunt's whole life) as a compact row, plus searches and AI calls per day.
    The browser slices and charts it, so the timeframe slider and the
    platform filter answer without a round trip."""
    return _analytics(hunt_id, days, user_id=user_id)


@scoped
def _analytics(session, hunt, days):
    t = hunts.table(session.connection(), hunt.id)
    now = utc_now()
    since = now - timedelta(days=days)
    labels = analytics.latest_labels(session, hunt.id)
    rows = []
    for r in session.execute(select(
            t.c.listing_id, t.c.matched_at, L.c.source, t.c.state, t.c.rejected_by, t.c.reject_reason, t.c.rank,
            L.c.price, t.c.is_relevant, t.c.seen_at, t.c.shortlisted_at, t.c.dismissed_at, t.c.notified_at,
            t.c.unpassed_at, t.c.search_term).join_from(t, L, L.c.id == t.c.listing_id)
            .where(t.c.matched_at >= since).order_by(desc(t.c.matched_at)).limit(50000)):
        reason = re.sub(r"\d+(?:\.\d+)?", "#", r.reject_reason) if r.reject_reason else None
        rows.append([_epoch(r.matched_at), r.source, r.state, r.rejected_by, reason,
                     r.rank, r.price, r.is_relevant, r.seen_at is not None, r.shortlisted_at is not None,
                     r.dismissed_at is not None, r.notified_at is not None, r.unpassed_at is not None,
                     r.search_term, (labels.get(r.listing_id) or {}).get("label")])
    rows.reverse()   # the newest 50000, oldest first
    a, day = ActionLog, func.date(ActionLog.at)
    runs = [[d, c, n, int(e or 0), int(f or 0), int(nw or 0), round(ms or 0)] for d, c, n, e, f, nw, ms in
            session.execute(select(day, a.connector, func.count(), func.sum(case((a.result != "ok", 1), else_=0)),
                                   func.sum(a.found), func.sum(a.new), func.avg(a.duration_ms))
                            .where(a.hunt_id == hunt.id, a.at >= since).group_by(day, a.connector))]
    j, jday = Judgement, func.date(Judgement.at)
    ai = [[d, s, n, c] for d, s, n, c in session.execute(
        select(jday, L.c.source, func.count(), func.sum(j.cost_usd)).join_from(j, L, L.c.id == j.listing_id)
        .where(j.hunt_id == hunt.id, j.model.is_not(None), j.at >= since).group_by(jday, L.c.source))]
    last = session.scalar(select(func.max(ActionLog.at)).where(ActionLog.hunt_id == hunt.id))
    return {"days": days, "now": _epoch(now), "fields": ROW_FIELDS, "rows": rows,
            "steps": [s.name for s in pipeline.context(session, hunt.id).steps],
            "runs": runs, "ai": ai, "last_run": last.isoformat() if last else None}


def _epoch(at) -> int:
    """Seconds since 1970 of a stored (naive UTC) time."""
    return calendar.timegm(at.timetuple())


@router.get("/hunts/{hunt_id}/heat")
def price_heat(hunt_id: int, user_id: int = Depends(current_user_id)):
    """[lat, lon, price per m²] over everything the hunt has matched that
    states an area: the map shades cheap and dear neighbourhoods from what
    was actually on offer."""
    return _heat(hunt_id, user_id=user_id)


@scoped
def _heat(session, hunt):
    from dealcourier.realestate import market

    t = hunts.table(session.connection(), hunt.id)
    area = func.json_extract(L.c.attributes, "$.living_area_m2")
    rows = session.execute(select(L.c.lat, L.c.lon, L.c.price, area).join_from(t, L, L.c.id == t.c.listing_id)
                           .where(L.c.lat.is_not(None), L.c.price > 0, area >= market.MIN_AREA_M2)
                           .limit(20000)).all()
    out = [[round(a, 5), round(b, 5), round(p / m, 1)] for a, b, p, m in rows]
    if out:
        low, high = market.plausible([p[2] for p in out])
        out = [p for p in out if low <= p[2] <= high]
    values = sorted(p[2] for p in out)
    return {"points": out, "p10": values[len(values) // 10] if values else None,
            "p90": values[len(values) * 9 // 10] if values else None}


@router.get("/geo/search")
def geo_search(q: str, user_id: int = Depends(current_user_id)):
    """Place and address autocomplete for the hunt editor, from the provider
    of the user's home country."""
    home = users.home_place(user_id)
    return {"results": geo.search(q, home.country if home else None)}
