"""Cross-source duplicate detection.

The same flat shows up on flatfox, on RealAdvisor (which aggregates flatfox
among others) and sometimes on tutti. Evaluating and alerting it three times
costs three times and buries the queue, so a later copy is linked to the first
one and skipped.

Two independent signals, either sufficient:
* the same spot (≤ 40 m, both precise), same room count, price within 3%;
* the same cover photo (dHash within a few bits) and a price within 10% --
  catches the copies whose coordinates were geocoded differently. The price
  check matters: agencies reuse one building photo or their logo as the cover
  of every flat they let in a block.
"""

from datetime import timedelta

from sqlalchemy import and_, select

from dealcourier.db.models import Listing
from dealcourier.distance import haversine_km
from dealcourier.timeutil import utc_now

MAX_METERS = 40
PRICE_TOLERANCE = 0.03
HASH_BITS = 6
LOOKBACK_DAYS = 60
PRECISE = ("exact", "address")


def find_geo_duplicate(session, listing: Listing) -> int | None:
    if listing.latitude is None or listing.geo_precision not in PRECISE or not listing.price:
        return None
    d = 0.0006  # ~60 m box; the exact distance is checked below
    rows = session.execute(
        select(Listing.id, Listing.latitude, Listing.longitude, Listing.price,
               Listing.rooms, Listing.platform)
        .where(and_(
            # Only older rows can be the original, so re-evaluating an
            # original can never turn it into a copy of its own duplicate.
            Listing.id < listing.id,
            Listing.platform != listing.platform,
            Listing.duplicate_of_id.is_(None),
            Listing.geo_precision.in_(PRECISE),
            Listing.latitude.between(listing.latitude - d, listing.latitude + d),
            Listing.longitude.between(listing.longitude - d, listing.longitude + d),
            Listing.scraped_at >= utc_now() - timedelta(days=LOOKBACK_DAYS),
        ))
        .order_by(Listing.id)
    ).all()
    for row in rows:
        if haversine_km(listing.latitude, listing.longitude, row.latitude, row.longitude) * 1000 > MAX_METERS:
            continue
        if listing.rooms is not None and row.rooms is not None and listing.rooms != row.rooms:
            continue
        if abs(row.price - listing.price) > PRICE_TOLERANCE * max(row.price, listing.price):
            continue
        return row.id
    return None


def from_email(listing: Listing | None) -> bool:
    return bool(listing is not None and (listing.property_details or {}).get("from_email"))


def find_smg_match(session, listing: Listing) -> int | None:
    """Exact cross-source match on the SMG listing id.

    Homegate and ImmoScout24 share listing ids, Flatfox records them as
    `smg_id`, and alert listings from both portals carry it too. Any of them
    can arrive first, so this matches on the id alone. The id is the flat.
    """
    from sqlalchemy import func

    smg = (listing.property_details or {}).get("smg_id")
    if not smg:
        return None
    return session.execute(
        select(Listing.id).where(
            Listing.id != listing.id,
            Listing.platform != listing.platform,
            Listing.duplicate_of_id.is_(None),
            func.json_extract(Listing.property_details, "$.smg_id") == str(smg),
        ).order_by(Listing.id)
    ).scalars().first()


def hamming(a: str, b: str) -> int:
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def find_image_duplicate(session, listing: Listing) -> int | None:
    if not listing.image_hash:
        return None
    rows = session.execute(
        select(Listing.id, Listing.image_hash, Listing.price, Listing.rooms)
        .where(and_(
            Listing.id < listing.id,
            Listing.platform != listing.platform,
            Listing.duplicate_of_id.is_(None),
            Listing.image_hash.is_not(None),
            Listing.scraped_at >= utc_now() - timedelta(days=LOOKBACK_DAYS),
        ))
        .order_by(Listing.id)
    ).all()
    for row in rows:
        try:
            if hamming(listing.image_hash, row.image_hash) > HASH_BITS:
                continue
        except ValueError:
            continue
        if listing.price and abs(row.price - listing.price) > 0.10 * max(row.price, listing.price):
            continue
        if listing.rooms is not None and row.rooms is not None and listing.rooms != row.rooms:
            continue
        return row.id
    return None
