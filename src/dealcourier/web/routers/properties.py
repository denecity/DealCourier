"""Homes: the property listings, their map, and place search.

Separate from /listings because the questions differ: rooms, area, price per
m², commute and noise rather than resale factor and auction deadlines. The
commute and noise filters read the JSON location report, so they are applied
in Python after the SQL filters; at personal scale that is a few thousand rows
at most, and it keeps the report schema free to grow.
"""

from datetime import timedelta

from fastapi import APIRouter, Query
from sqlalchemy import and_, func, or_, select

from dealcourier.db.engine import get_session
from dealcourier.db.models import Listing
from dealcourier.realestate import geo, market
from dealcourier.scheduler import eval_queue
from dealcourier.timeutil import utc_now
from dealcourier.web.routers.dashboard import NEAR_MISS_MARGIN, _listing_to_dict

router = APIRouter(tags=["properties"])

# Rows considered before the Python-side filters. Far above what one person's
# hunts accumulate in the lookback windows the UI offers.
SCAN_LIMIT = 5000


def best_commute(listing: Listing) -> dict | None:
    commutes = [c for c in ((listing.geo_report or {}).get("commutes") or [])
                if c.get("minutes") is not None]
    return min(commutes, key=lambda c: c["minutes"]) if commutes else None


def price_per_m2(listing: Listing) -> float | None:
    if listing.living_area_m2 and listing.price:
        return round(listing.price / listing.living_area_m2, 1)
    return None


def property_dict(listing: Listing, full: bool = False) -> dict:
    data = _listing_to_dict(listing)
    report = listing.geo_report or {}
    commute = best_commute(listing)
    data.update({
        "latitude": listing.latitude,
        "longitude": listing.longitude,
        "geo_precision": listing.geo_precision,
        "rooms": listing.rooms,
        "living_area_m2": listing.living_area_m2,
        "price_per_m2": price_per_m2(listing),
        "score": listing.score,
        "duplicate_of_id": listing.duplicate_of_id,
        "property_details": listing.property_details,
        "best_commute": commute,
        "road_noise_db": report.get("road_noise_db"),
        "oev_class": report.get("oev_class"),
        "image_count": len(listing.image_urls or []),
        "has_photo_analysis": bool(listing.image_analysis and not listing.image_analysis.get("error")),
    })
    if full:
        data.update({
            "image_urls": listing.image_urls or [],
            "geo_report": listing.geo_report,
            "market": listing.market,
            "image_analysis": listing.image_analysis,
        })
    else:
        # The list does not need the full text, and with hundreds of rows it
        # is most of the payload.
        data["description"] = None
    return data


def _query(search_item_id=None, platform=None, verdict=None, q=None, min_price=None,
           max_price=None, min_rooms=None, max_rooms=None, min_area=None, min_score=None,
           listed_within_hours=None, include_duplicates=False):
    query = select(Listing).where(Listing.property_details.is_not(None))
    if search_item_id:
        query = query.where(Listing.search_item_id.in_(search_item_id))
    if platform:
        query = query.where(Listing.platform.in_(platform))
    if not include_duplicates:
        query = query.where(Listing.duplicate_of_id.is_(None))
    if q:
        needle = f"%{q.strip()}%"
        query = query.where(or_(Listing.title.ilike(needle), Listing.description.ilike(needle),
                                Listing.location.ilike(needle), Listing.postcode.ilike(needle)))
    if verdict:
        clauses = []
        for name in verdict:
            if name == "passed":
                clauses.append(Listing.passed_filters == True)
            elif name == "near_miss":
                clauses.append(and_(Listing.is_relevant == True, Listing.passed_filters == False,
                                    Listing.unpassed_at.is_(None),
                                    Listing.value_factor >= NEAR_MISS_MARGIN))
            elif name == "relevant":
                clauses.append(Listing.is_relevant == True)
            elif name == "irrelevant":
                clauses.append(Listing.is_relevant == False)
            elif name == "prefiltered":
                clauses.append(Listing.eval_reasoning.like("Prefiltered%"))
            elif name == "pending":
                clauses.append(Listing.evaluated == False)
            elif name == "shortlisted":
                clauses.append(Listing.shortlisted == True)
            elif name == "unpassed":
                clauses.append(Listing.unpassed_at.is_not(None))
            elif name == "dismissed":
                clauses.append(Listing.dismissed_at.is_not(None))
        if clauses:
            query = query.where(or_(*clauses))
    if not (verdict and "dismissed" in verdict):
        query = query.where(Listing.dismissed_at.is_(None))
    if min_price is not None:
        query = query.where(Listing.price >= min_price)
    if max_price is not None:
        query = query.where(Listing.price <= max_price)
    if min_rooms is not None:
        query = query.where(Listing.rooms >= min_rooms)
    if max_rooms is not None:
        query = query.where(Listing.rooms <= max_rooms)
    if min_area is not None:
        query = query.where(Listing.living_area_m2 >= min_area)
    if min_score is not None:
        query = query.where(Listing.score >= min_score)
    if listed_within_hours is not None:
        cutoff = utc_now() - timedelta(hours=listed_within_hours)
        query = query.where(func.coalesce(Listing.listed_at, Listing.scraped_at) >= cutoff)
    return query.order_by(Listing.scraped_at.desc()).limit(SCAN_LIMIT)


def _post_filter(listings, max_commute, max_noise):
    out = []
    for listing in listings:
        if max_commute is not None:
            commute = best_commute(listing)
            if commute is None or commute["minutes"] > max_commute:
                continue
        if max_noise is not None:
            noise = (listing.geo_report or {}).get("road_noise_db")
            if noise is not None and noise > max_noise:
                continue
        out.append(listing)
    return out


SORTS = {
    "scraped_at": (lambda l: l.listed_at or l.scraped_at, True),
    "score": (lambda l: l.score if l.score is not None else -1, True),
    "value_factor": (lambda l: l.value_factor if l.value_factor is not None else -1, True),
    "price": (lambda l: l.price, False),
    "price_per_m2": (lambda l: price_per_m2(l) or 1e9, False),
    "commute": (lambda l: (best_commute(l) or {}).get("minutes", 1e9), False),
}


def _filtered(session, sort="scraped_at", max_commute=None, max_noise=None, **sql) -> list[Listing]:
    rows = session.execute(_query(**sql)).scalars().all()
    rows = _post_filter(rows, max_commute, max_noise)
    key, reverse = SORTS.get(sort, SORTS["scraped_at"])
    return sorted(rows, key=key, reverse=reverse)


@router.get("/properties")
def list_properties(
    search_item_id: list[int] | None = Query(None),
    platform: list[str] | None = Query(None),
    verdict: list[str] | None = Query(None),
    q: str | None = None,
    min_price: int | None = None,
    max_price: int | None = None,
    min_rooms: float | None = None,
    max_rooms: float | None = None,
    min_area: float | None = None,
    min_score: float | None = None,
    max_commute: float | None = None,
    max_noise: float | None = None,
    listed_within_hours: float | None = None,
    include_duplicates: bool = False,
    sort: str = "scraped_at",
    page: int = Query(1, ge=1),
    per_page: int = Query(100, ge=1, le=500),
):
    session = get_session()
    try:
        rows = _filtered(
            session, sort=sort, max_commute=max_commute, max_noise=max_noise,
            search_item_id=search_item_id, platform=platform, verdict=verdict, q=q,
            min_price=min_price, max_price=max_price, min_rooms=min_rooms,
            max_rooms=max_rooms, min_area=min_area, min_score=min_score,
            listed_within_hours=listed_within_hours, include_duplicates=include_duplicates)
        start = (page - 1) * per_page
        return {
            "total": len(rows),
            "page": page,
            "per_page": per_page,
            "listings": [property_dict(l) for l in rows[start:start + per_page]],
        }
    finally:
        session.close()


@router.get("/properties/map")
def property_points(
    search_item_id: list[int] | None = Query(None),
    platform: list[str] | None = Query(None),
    verdict: list[str] | None = Query(None),
    q: str | None = None,
    min_price: int | None = None,
    max_price: int | None = None,
    min_rooms: float | None = None,
    max_rooms: float | None = None,
    min_area: float | None = None,
    min_score: float | None = None,
    max_commute: float | None = None,
    max_noise: float | None = None,
    listed_within_hours: float | None = None,
):
    """Compact points for the map: everything matching, no pagination."""
    session = get_session()
    try:
        rows = _filtered(
            session, sort="score", max_commute=max_commute, max_noise=max_noise,
            search_item_id=search_item_id, platform=platform, verdict=verdict, q=q,
            min_price=min_price, max_price=max_price, min_rooms=min_rooms,
            max_rooms=max_rooms, min_area=min_area, min_score=min_score,
            listed_within_hours=listed_within_hours)
        points = []
        for l in rows:
            if l.latitude is None:
                continue
            commute = best_commute(l)
            points.append({
                "id": l.id, "lat": l.latitude, "lon": l.longitude,
                "precision": l.geo_precision, "title": l.title, "price": l.price,
                "rooms": l.rooms, "area": l.living_area_m2, "ppm2": price_per_m2(l),
                "score": l.score, "vf": l.value_factor, "passed": l.passed_filters,
                "evaluated": l.evaluated, "platform": l.platform, "image": l.image_url,
                "commute": commute["minutes"] if commute else None,
                "shortlisted": bool(l.shortlisted),
            })
        return {"points": points}
    finally:
        session.close()


@router.get("/properties/heat")
def price_heat(offer_type: str = "rent", category: str = "apartment", days: int = 180):
    """[lat, lon, CHF per m²] for every stored listing of a kind. The map turns
    this into a price surface, which shows cheap and dear neighbourhoods at a
    glance -- built from what was actually listed, not from a published index."""
    session = get_session()
    try:
        rows = session.execute(
            select(Listing.latitude, Listing.longitude, Listing.price,
                   Listing.living_area_m2, Listing.property_details)
            .where(and_(
                Listing.property_details.is_not(None),
                Listing.duplicate_of_id.is_(None),
                Listing.latitude.is_not(None),
                Listing.living_area_m2 >= market.MIN_AREA_M2,
                Listing.price > 0,
                Listing.scraped_at >= utc_now() - timedelta(days=days),
            ))
            .limit(20000)
        ).all()
        out = []
        for lat, lon, price, area, details in rows:
            d = details or {}
            if d.get("offer_type") != offer_type or d.get("category") != category:
                continue
            per = price / area
            # Same sanity bounds as the comparables, so the map and the
            # evaluator agree on what a neighbourhood costs.
            if not market.plausible_per_m2(per, offer_type):
                continue
            out.append([round(lat, 5), round(lon, 5), round(per, 1)])
        values = sorted(p[2] for p in out)
        return {
            "points": out,
            "p10": values[len(values) // 10] if values else None,
            "p90": values[len(values) * 9 // 10] if values else None,
        }
    finally:
        session.close()


@router.get("/properties/{listing_id}")
def get_property(listing_id: int):
    session = get_session()
    try:
        listing = session.get(Listing, listing_id)
        if listing is None or listing.property_details is None:
            return {"error": "Not found"}
        data = property_dict(listing, full=True)
        copies = session.execute(
            select(Listing).where(Listing.duplicate_of_id == listing.id)
        ).scalars().all()
        data["also_listed"] = [
            {"id": c.id, "platform": c.platform, "url": c.url, "price": c.price}
            for c in copies
        ]
        if listing.duplicate_of_id:
            original = session.get(Listing, listing.duplicate_of_id)
            if original is not None:
                data["original"] = {"id": original.id, "platform": original.platform,
                                    "url": original.url, "price": original.price}
        return data
    finally:
        session.close()


@router.post("/properties/{listing_id}/reevaluate")
def reevaluate(listing_id: int):
    """Judge a home again, e.g. after setting a vision model. The location
    report is rebuilt too, since the hunt's anchors may have changed."""
    session = get_session()
    try:
        listing = session.get(Listing, listing_id)
        if listing is None or listing.property_details is None:
            return {"error": "Not found"}
        listing.evaluated = False
        listing.passed_filters = None
        listing.geo_report = None
        listing.image_analysis = None
        session.commit()
    finally:
        session.close()
    eval_queue.submit([listing_id])
    return {"status": "queued"}


@router.get("/geo/search")
def geo_search(q: str):
    """Place and address autocomplete for the hunt editor (federal geoportal)."""
    return {"results": geo.search_places(q)}
