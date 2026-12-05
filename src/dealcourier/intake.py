"""Intake: everything connectors see goes into the database here, and only here.

One writer thread (v3 roadmap §4, D13) takes each query's sightings and

1. upserts them by (source, source_id), writing a `listing_versions` row with
   only what changed and deriving `events` (new, price, text, gone, back);
2. marks listings gone that a whole-scope answer no longer lists;
3. links listings that are the same thing on several sources into one entity;
4. matches them to hunts -- the hunt whose query found them, plus, for area
   and inbox answers, every hunt whose areas contain them -- as `new` rows in
   those hunts' tables, queued for their pipelines.

A listing is stored once however many hunts want it; a hunt never "owns" one.
"""

import logging
import queue
import re
import threading
from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import and_, func, select

from dealcourier import geo, pipeline
from dealcourier.connectors import Query, Sighting
from dealcourier.db import hunts
from dealcourier.db.engine import get_session
from dealcourier.db.models import Event, Listing, ListingVersion, SearchItem
from dealcourier.geo import haversine_km
from dealcourier.timeutil import utc_now

logger = logging.getLogger("dealcourier.intake")

TRACKED = ("url", "title", "text", "price", "currency", "price_period", "lat", "lon",
           "geo_precision", "postcode", "place", "address", "images")
# Answers that list everything in their scope, so an absence means "gone".
WHOLE_SCOPE = ("area", "feed")
# Answers worth matching to every hunt whose areas contain them.
PLACED = ("area", "inbox")

# Entity matching (was realestate/dedupe.py). Two independent signals:
# * the same spot (≤ 40 m, both precise), same room count, price within 3%;
# * the same cover photo (dHash within a few bits) and a price within 10% --
#   the price check matters: agencies reuse one photo for a whole block.
MAX_METERS = 40
PRICE_TOLERANCE = 0.03
HASH_BITS = 6
LOOKBACK_DAYS = 60
PRECISE = ("exact", "address")


@dataclass
class Batch:
    sightings: list[Sighting]
    query: Query
    hunt_id: int | None = None          # the hunt whose generator asked
    term: str | None = None             # the search term, for text queries
    source: str = ""                    # the connector that answered
    present: set | None = None          # every id a whole-scope answer listed
    future: Future = field(default_factory=Future)


# ─── The writer thread ───────────────────────────────────────────────

_queue: "queue.Queue[Batch]" = queue.Queue()
_lock = threading.Lock()
_thread: threading.Thread | None = None


def submit(batch: Batch) -> Future:
    """Hand a batch to the writer; the future resolves to {hunt_id: new ids}."""
    global _thread
    with _lock:
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_run, name="intake", daemon=True)
            _thread.start()
    _queue.put(batch)
    return batch.future


def _run() -> None:
    while True:
        batch = _queue.get()
        session = get_session()
        try:
            batch.future.set_result(ingest(session, batch))
        except Exception as e:
            session.rollback()
            logger.error(f"Intake failed for a {batch.query.type} batch: {e}", exc_info=True)
            batch.future.set_exception(e)
        finally:
            session.close()


def ingest(session, batch: Batch) -> dict[int, list[int]]:
    """Store one answer; returns {hunt_id: listing ids new to that hunt}."""
    sightings = list({(s.source, s.source_id): s for s in batch.sightings}.values())
    existing = {(l.source, l.source_id): l for source in {s.source for s in sightings}
                for l in session.scalars(select(Listing).where(
                    Listing.source == source,
                    Listing.source_id.in_([s.source_id for s in sightings if s.source == source])))}
    # New ones are located before anything is written: geocoding writes its
    # cache in a session of its own, and would wait out the busy timeout
    # behind ours.
    for s in sightings:
        if (s.source, s.source_id) not in existing:
            try:
                locate(s, streets=batch.query.type in PLACED)
            except Exception as e:  # an enrichment, never a blocker
                logger.debug(f"Could not locate {s.source}:{s.source_id}: {e}")

    targets = _hunts(session, batch)
    covers = area_matchers(targets)
    stored, fresh = [], []
    for s in sightings:
        listing = existing.get((s.source, s.source_id))
        if listing is not None and s.lat is None:   # matched where it was located
            s.lat, s.lon = listing.lat, listing.lon
        wanted =[h for h in targets if h.id == batch.hunt_id or covers[h.id](s)]
        if listing is None:
            if not wanted:   # e.g. a nationwide alert: no hunt will ever judge it
                continue
            listing = Listing(**_fields(s), source=s.source, source_id=s.source_id,
                              first_seen=s.seen_at, last_seen=s.seen_at)
            session.add(listing)
            fresh.append(listing)
        else:
            _update(session, listing, s)
        stored.append((listing, wanted))
    session.flush()

    for listing in fresh:
        session.add(Event(listing_id=listing.id, at=listing.first_seen, type="new"))
        other = same_listing(session, listing)
        if other is not None:
            link(session, listing, other)
    if batch.query.type in WHOLE_SCOPE and batch.present is not None:
        _mark_gone(session, batch)

    matched: dict[int, list[int]] = {}
    for hunt in targets:
        rows = {listing.id: {"search_term": batch.term if hunt.id == batch.hunt_id else None}
                for listing, wanted in stored if hunt in wanted}
        new = hunts.match(session, hunt.id, rows)
        if new:
            matched[hunt.id] = new
    session.commit()
    for hunt_id, ids in matched.items():
        pipeline.submit([(hunt_id, i) for i in ids])
    return matched


# ─── Upsert, versions, events ────────────────────────────────────────

def _fields(s: Sighting) -> dict:
    return {"url": s.url, "title": (s.title or "")[:500], "text": s.text or "",
            "price": s.price, "currency": s.currency or "", "price_period": s.price_period,
            "country": s.country, "lat": s.lat, "lon": s.lon, "geo_precision": s.geo_precision,
            "postcode": s.postcode, "place": s.place, "address": s.address,
            "images": list(s.images), "attributes": dict(s.attributes)}


def _update(session, listing: Listing, s: Sighting) -> None:
    """Fold a repeat sighting in. Empty values never overwrite known ones: a
    thinner answer (an alert email) must not erase a richer one."""
    new = _fields(s)
    changed = {k: [getattr(listing, k), new[k]] for k in TRACKED
               if new[k] not in (None, "", []) and new[k] != getattr(listing, k)}
    old_attributes = listing.attributes or {}
    attributes = {k: [old_attributes.get(k), v] for k, v in new["attributes"].items()
                  if v is not None and v != old_attributes.get(k)}
    for key, (_, value) in changed.items():
        setattr(listing, key, value)
    if attributes:
        listing.attributes = {**old_attributes, **{k: v for k, (_, v) in attributes.items()}}
        changed["attributes"] = attributes
    if changed:
        session.add(ListingVersion(listing_id=listing.id, seen_at=s.seen_at, changed=changed))
    if "price" in changed:
        session.add(Event(listing_id=listing.id, at=s.seen_at, type="price",
                          detail={"from": changed["price"][0], "to": changed["price"][1]}))
    if "title" in changed or "text" in changed:
        session.add(Event(listing_id=listing.id, at=s.seen_at, type="text"))
    if listing.status == "gone":
        session.add(Event(listing_id=listing.id, at=s.seen_at, type="back"))
    listing.status, listing.last_seen = "active", s.seen_at


def _mark_gone(session, batch: Batch) -> None:
    """Listings a whole-scope answer covers but no longer lists are gone.

    The scope is the query's circle and its filters; anything outside them is
    left alone, so a missed listing can only be reported late, never wrongly.
    """
    area, filters = batch.query.value, batch.query.filters
    d = area["radius_km"] / 75.0
    for listing in session.scalars(select(Listing).where(
            Listing.source == batch.source, Listing.status == "active",
            Listing.source_id.not_in(batch.present),
            Listing.lat.between(area["lat"] - d, area["lat"] + d),
            Listing.lon.between(area["lon"] - d, area["lon"] + d))):
        a = listing.attributes or {}
        if haversine_km(area["lat"], area["lon"], listing.lat, listing.lon) > area["radius_km"]:
            continue
        if filters.get("offer_type") and a.get("offer_type") != filters["offer_type"]:
            continue
        if a.get("category") not in (filters.get("categories") or [a.get("category")]):
            continue
        if filters.get("price_max") and (listing.price or 0) > filters["price_max"]:
            continue
        listing.status = "gone"
        session.add(Event(listing_id=listing.id, at=utc_now(), type="gone"))


# ─── Hunt matching ───────────────────────────────────────────────────

def _hunts(session, batch: Batch) -> list[SearchItem]:
    """The asking hunt, plus the enabled hunts with areas for placed answers."""
    query = select(SearchItem).where(SearchItem.id == batch.hunt_id)
    if batch.query.type in PLACED:
        query = select(SearchItem).where(
            (SearchItem.id == batch.hunt_id) |
            ((SearchItem.enabled == True) & SearchItem.property_criteria.is_not(None)))
    return list(session.scalars(query))


def area_matchers(targets: list[SearchItem]) -> dict:
    """Per hunt: does its area search cover a sighting -- its source, one of
    its areas, and the filters its own area queries would push down?"""
    from dealcourier.pipeline.config import Criteria, in_any_area

    def matcher(hunt):
        c = Criteria.from_item(hunt)
        return lambda s: bool(
            c.areas and s.source in (hunt.platforms or [])
            and in_any_area(s.lat, s.lon, c.areas)
            and s.attributes.get("offer_type", c.offer_type) == c.offer_type
            and (not c.categories or s.attributes.get("category", c.categories[0]) in c.categories))

    return {h.id: matcher(h) if h.property_criteria else (lambda s: False) for h in targets}


# ─── Location ────────────────────────────────────────────────────────

# "Neustadt 68", "Binzmühlestrasse 191a", "Rue de Lausanne 12". Only used for
# placed answers, to lift a postcode-centroid pin to the real building.
_STREET = re.compile(
    r"\b([A-ZÄÖÜ][\wäöüéèà.\-]*(?:strasse|str\.|gasse|weg|platz|allee|rain|ring|quai|halde|steig|hof)"
    r"|(?:Rue|Avenue|Chemin|Route|Via) [\wäöüéèà' \-]{2,30}?)\s+(\d{1,4}[a-z]?)\b"
)


def locate(s: Sighting, streets: bool = True) -> None:
    """Fill coordinates for a sighting that arrived without them.

    Best evidence first: a street address (the alert's own, or one in the
    text), then the postcode, then the place name. `geo_precision` records
    which, because a postcode centroid is fine for a commute estimate and
    useless for a noise reading. Street lookups go over the network, so they
    are only tried for placed answers.
    """
    if s.lat is not None:
        s.geo_precision = s.geo_precision or "exact"
        return
    street = s.attributes.get("street")
    match = _STREET.search(f"{s.title}\n{s.text or ''}")
    if streets and not street and match:
        street = f"{match.group(1)} {match.group(2)}"
    if streets and street and (s.postcode or s.place):
        hit = geo.geocode(" ".join(f"{street} {s.postcode or ''} {s.place or ''}".split()), s.country)
        if hit and hit["precision"] == "address":
            near = geo.postcode(s.postcode, s.country)
            # Geocoders happily return the same street name in another region;
            # only accept it near the stated postcode.
            if near is None or haversine_km(hit["lat"], hit["lon"], *near) <= 8:
                s.lat, s.lon, s.geo_precision = hit["lat"], hit["lon"], "address"
                s.address = s.address or hit.get("label")
                return
    coords, precision = geo.postcode(s.postcode, s.country), "postcode"
    if coords is None:
        coords, precision = geo.place(s.place, s.country), "place"
    if coords is not None:
        (s.lat, s.lon), s.geo_precision = coords, precision


# ─── Entities ────────────────────────────────────────────────────────

def _displayed():
    return (Listing.entity_id.is_(None)) | (Listing.entity_id == Listing.id)


def same_listing(session, listing: Listing) -> Listing | None:
    """The same thing already stored from another source: the shared SMG id
    (Homegate, ImmoScout24 and Flatfox's `smg_id`), else the same spot."""
    others = and_(Listing.id != listing.id, Listing.source != listing.source, _displayed())
    smg = (listing.attributes or {}).get("smg_id")
    if smg:
        hit = session.scalars(select(Listing).where(
            others, func.json_extract(Listing.attributes, "$.smg_id") == str(smg))
            .order_by(Listing.id)).first()
        if hit is not None:
            return hit
    if listing.lat is None or listing.geo_precision not in PRECISE or not listing.price:
        return None
    d = 0.0006  # ~60 m box; the exact distance is checked below
    rooms = (listing.attributes or {}).get("rooms")
    for row in session.scalars(select(Listing).where(
            others, Listing.geo_precision.in_(PRECISE),
            Listing.lat.between(listing.lat - d, listing.lat + d),
            Listing.lon.between(listing.lon - d, listing.lon + d),
            Listing.first_seen >= utc_now() - timedelta(days=LOOKBACK_DAYS)).order_by(Listing.id)):
        other_rooms = (row.attributes or {}).get("rooms")
        if haversine_km(listing.lat, listing.lon, row.lat, row.lon) * 1000 > MAX_METERS:
            continue
        if rooms is not None and other_rooms is not None and rooms != other_rooms:
            continue
        if abs((row.price or 0) - listing.price) > PRICE_TOLERANCE * max(row.price or 0, listing.price):
            continue
        return row
    return None


def same_photo(session, listing: Listing) -> Listing | None:
    """Same cover photo and a similar price; needs `attributes.image_hash`,
    which is set where the photos are downloaded anyway (the evaluator)."""
    mine = (listing.attributes or {}).get("image_hash")
    if not mine:
        return None
    rooms = (listing.attributes or {}).get("rooms")
    for row in session.scalars(select(Listing).where(
            Listing.id < listing.id, Listing.source != listing.source, _displayed(),
            func.json_extract(Listing.attributes, "$.image_hash").is_not(None),
            Listing.first_seen >= utc_now() - timedelta(days=LOOKBACK_DAYS)).order_by(Listing.id)):
        a = row.attributes or {}
        try:
            if bin(int(mine, 16) ^ int(a["image_hash"], 16)).count("1") > HASH_BITS:
                continue
        except ValueError:
            continue
        if listing.price and abs((row.price or 0) - listing.price) > 0.10 * max(row.price or 0, listing.price):
            continue
        if rooms is not None and a.get("rooms") is not None and rooms != a.get("rooms"):
            continue
        return row
    return None


def thin(listing: Listing) -> bool:
    """A copy from an alert email: no ad text and one photo at most."""
    return bool((listing.attributes or {}).get("from_email"))


def link(session, listing: Listing, other: Listing) -> None:
    """Join `listing` to `other`'s entity. The displayed member stays, unless
    it is a thin alert copy and the newcomer is not: the richer record wins
    regardless of age."""
    display = session.get(Listing, other.entity_id or other.id)
    if thin(display) and not thin(listing):
        for member in session.scalars(select(Listing).where(Listing.entity_id == display.id)):
            member.entity_id = listing.id
        display.entity_id = listing.entity_id = listing.id
    else:
        display.entity_id = listing.entity_id = display.id
