"""Running property hunts inside the scrape cycle.

The scheduler hands each platform worker the hunts that use it. For a property
platform the worker asks the source once per distinct search area (several
hunts covering the same city share one request), stores what is new, and
queues it for evaluation -- the same contract as the goods marketplaces, so
the run bookkeeping, the evaluation queue and the alerts are shared.
"""

import logging
import re
import time

from dealcourier.db.models import Listing
from dealcourier.distance import coords_for_place, coords_for_postcode, get_origin, haversine_km
from dealcourier.realestate import dedupe, geo
from dealcourier.realestate.criteria import Criteria
from dealcourier.realestate.sources import registry
from dealcourier.timeutil import utc_now

logger = logging.getLogger("dealcourier.realestate.scrape")

# "Neustadt 68", "Binzmühlestrasse 191a", "Rue de Lausanne 12". Only used for
# text-only sources, to lift a postcode-centroid pin to the real building.
_STREET = re.compile(
    r"\b([A-ZÄÖÜ][\wäöüéèà.\-]*(?:strasse|str\.|gasse|weg|platz|allee|rain|ring|quai|halde|steig|hof)"
    r"|(?:Rue|Avenue|Chemin|Route|Via) [\wäöüéèà' \-]{2,30}?)\s+(\d{1,4}[a-z]?)\b"
)


def locate(listing: Listing) -> None:
    """Fill coordinates for a listing that arrived without them.

    Best evidence first: a street address in the text, then the postcode,
    then the place name. `geo_precision` records which, because a postcode
    centroid is fine for a commute estimate and useless for a noise reading.
    """
    if listing.latitude is not None:
        if listing.geo_precision is None:
            listing.geo_precision = "exact"
        return

    text = f"{listing.title}\n{listing.description or ''}"
    match = _STREET.search(text)
    if match and (listing.postcode or listing.location):
        query = f"{match.group(1)} {match.group(2)} {listing.postcode or ''} {listing.location or ''}"
        hit = geo.geocode(" ".join(query.split()))
        if hit and hit.get("origin") == "address":
            near_postcode = coords_for_postcode(listing.postcode)
            # The federal search happily returns the same street name in
            # another canton; only accept it near the stated postcode.
            if near_postcode is None or haversine_km(
                    hit["lat"], hit["lon"], *near_postcode) <= 8:
                listing.latitude, listing.longitude = hit["lat"], hit["lon"]
                listing.geo_precision = "address"
                details = dict(listing.property_details or {})
                details.setdefault("address", hit.get("label"))
                listing.property_details = details
                return

    coords = coords_for_postcode(listing.postcode)
    precision = "postcode"
    if coords is None:
        coords, precision = coords_for_place(listing.location), "place"
    if coords is not None:
        listing.latitude, listing.longitude = coords
        listing.geo_precision = precision


def store(session, hunt_id: int, raws, seen: set) -> list[int]:
    """Insert unseen property listings; returns the new ids.

    Duplicates of a flat already stored from another source are inserted too
    -- so they are not re-fetched every cycle -- but linked to the original,
    which makes the evaluator skip them at no cost.
    """
    origin = get_origin()
    pending: list[Listing] = []
    for raw in raws:
        if raw.platform_id in seen:
            continue
        seen.add(raw.platform_id)
        listing = Listing(
            platform=raw.platform, platform_id=raw.platform_id, search_item_id=hunt_id,
            title=raw.title[:500], description=raw.description, category=raw.category,
            price=raw.price, currency=raw.currency, url=raw.url, image_url=raw.image_url,
            search_term=raw.search_term, seller_name=raw.seller_name,
            postcode=raw.postcode, location=raw.location, listed_at=raw.listed_at,
            latitude=raw.latitude, longitude=raw.longitude, geo_precision=raw.geo_precision,
            rooms=raw.rooms, living_area_m2=raw.living_area_m2,
            image_urls=raw.image_urls or [], property_details=raw.property_details or {},
            scraped_at=utc_now(),
        )
        # Located before anything is inserted. Geocoding writes its cache in
        # a session of its own, and SQLite allows one writer: doing this after
        # the first flush made every cache write wait out the full busy
        # timeout behind our own open transaction -- 15 s per listing.
        try:
            locate(listing)
        except Exception as e:  # geocoding is an enrichment, never a blocker
            logger.debug(f"Could not locate {raw.platform}:{raw.platform_id}: {e}")
        if listing.latitude is not None:
            listing.distance_km = round(
                haversine_km(origin[0], origin[1], listing.latitude, listing.longitude), 1)
        pending.append(listing)

    new_ids = []
    for listing in pending:
        session.add(listing)
        session.flush()
        original = dedupe.find_smg_match(session, listing) or dedupe.find_geo_duplicate(session, listing)
        if original:
            first = session.get(Listing, original)
            if dedupe.from_email(first) and not dedupe.from_email(listing):
                # The richer record wins regardless of age: an alert email
                # has no text and one photo, the portal copy has both. The
                # email copy steps aside instead of hiding the full one.
                first.duplicate_of_id = listing.id
            else:
                listing.duplicate_of_id = original
        new_ids.append(listing.id)
    session.commit()
    return new_ids


def release_priority(session) -> list[int]:
    """Flatfox listings rejected as premium-only whose period has now ended.

    They are reset to unjudged and their ids returned for the evaluation
    queue, so a flat that was only premium-contactable last week is judged
    and alerted the moment anyone can contact the advertiser.
    """
    from sqlalchemy import select

    from dealcourier.realestate.criteria import PRIORITY_REASON
    from dealcourier.realestate.sources.flatfox import priority_active

    rows = session.execute(
        select(Listing).where(
            Listing.platform == "flatfox",
            Listing.eval_reasoning.like(f"Prefiltered: {PRIORITY_REASON}%"),
        )
    ).scalars().all()
    released = []
    for listing in rows:
        if priority_active((listing.property_details or {}).get("priority_until")):
            continue
        listing.evaluated = False
        listing.passed_filters = None
        listing.eval_reasoning = None
        released.append(listing.id)
    if released:
        session.commit()
        logger.info(f"flatfox: {len(released)} listing(s) left the premium-only period")
    return released


def area_key(area, criteria: Criteria) -> tuple:
    return (round(area.lat, 3), round(area.lon, 3), round(area.radius_km, 1),
            area.realadvisor_slug, criteria.offer_type, tuple(sorted(criteria.categories)))


def scrape_platform(platform: str, plans, results, session, seen: set, on_area) -> None:
    """Query one property source for every property hunt that uses it.

    `results` maps hunt id -> the scheduler's PlatformResult and is updated in
    place; `on_area(found, new_ids)` runs after every area, which is where the
    scheduler queues evaluation and advances the live progress display.
    """
    source_cls = registry().get(platform)
    if source_cls is None:
        for plan in plans:
            results[plan.item_id].error = f"Unknown property source {platform}"
        return

    source = source_cls()
    fetched: dict[tuple, list] = {}
    try:
        for plan in plans:
            criteria = Criteria.from_dict(plan.criteria)
            result = results[plan.item_id]
            if not criteria.areas:
                result.error = "no search areas configured"
                continue
            for area in criteria.areas:
                key = area_key(area, criteria)
                started = time.monotonic()
                if key not in fetched:
                    try:
                        fetched[key] = source.search_area(area, criteria, seen)
                    except Exception as e:
                        logger.error(f"{platform}: area {area.label} failed: {e}")
                        result.error = str(e)[:300]
                        fetched[key] = []
                raws = fetched[key]
                ids = store(session, plan.item_id, raws, seen)
                result.found += len(raws)
                result.terms_queried += 1
                result.new_ids.extend(ids)
                logger.info(
                    f"{platform} · {plan.name} · {area.label}: "
                    f"{len(raws):>3} found, {len(ids):>3} new "
                    f"({time.monotonic() - started:.1f}s)"
                )
                on_area(len(raws), ids)
    finally:
        source.close()
