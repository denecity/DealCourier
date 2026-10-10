"""Local market comparables from what has already been scraped.

The fair-price estimate is anchored here rather than in the model's memory of
Swiss rents, which is neither local nor current. Comparables are stored
listings of the same offer type and category near the same point, priced per
square metre, so a 45 m² flat and a 90 m² flat compare fairly.

The comparison set grows with use: the first cycles of a new hunt have few
comps and say so, and the evaluator caps its confidence accordingly.
"""

from datetime import timedelta
from statistics import median, quantiles

from sqlalchemy import and_, select

from dealcourier.db.models import Listing
from dealcourier.distance import haversine_km
from dealcourier.timeutil import utc_now

RADII_KM = (1.5, 3.0, 6.0)
MIN_COMPS = 8
LOOKBACK_DAYS = 180
MIN_AREA_M2 = 15


def plausible_per_m2(per_m2: float, offer: str) -> bool:
    """Swiss rents run roughly 12-60 CHF/m² a month and purchases 4,000-25,000
    CHF/m²; the bounds sit wide around that, cutting only data-entry errors and
    mislabelled parking that would otherwise drag a median."""
    return 8 <= per_m2 <= 150 if offer == "rent" else 1500 <= per_m2 <= 60000


def comparables(session, listing: Listing) -> dict:
    details = listing.property_details or {}
    offer = details.get("offer_type")
    category = details.get("category")
    out: dict = {"n": 0}
    if listing.latitude is None or not offer:
        out["note"] = "no coordinates" if listing.latitude is None else "unknown offer type"
        return out

    # A bounding box on the indexed lat/lon columns first, the exact circle in
    # Python after: cheap even with years of listings.
    widest = RADII_KM[-1]
    dlat = widest / 111.0
    dlon = widest / 75.0  # cos(47°) * 111, conservative for all of Switzerland
    rows = session.execute(
        select(Listing.id, Listing.latitude, Listing.longitude, Listing.price,
               Listing.living_area_m2, Listing.rooms, Listing.property_details)
        .where(and_(
            Listing.id != listing.id,
            Listing.duplicate_of_id.is_(None),
            Listing.latitude.between(listing.latitude - dlat, listing.latitude + dlat),
            Listing.longitude.between(listing.longitude - dlon, listing.longitude + dlon),
            # Below this it is a parking space, a storage room or a typo.
            Listing.living_area_m2 >= MIN_AREA_M2,
            Listing.price > 0,
            Listing.scraped_at >= utc_now() - timedelta(days=LOOKBACK_DAYS),
        ))
    ).all()

    candidates = []
    for row in rows:
        d = row.property_details or {}
        if d.get("offer_type") != offer or d.get("category") != category:
            continue
        per_m2 = row.price / row.living_area_m2
        # Parking spots and data-entry errors (a 4 m² "flat") wreck a median.
        if not plausible_per_m2(per_m2, offer):
            continue
        distance = haversine_km(listing.latitude, listing.longitude, row.latitude, row.longitude)
        candidates.append((distance, per_m2, row.rooms))

    for radius in RADII_KM:
        within = [c for c in candidates if c[0] <= radius]
        if listing.rooms is not None:
            similar = [c for c in within if c[2] is None or abs(c[2] - listing.rooms) <= 1]
            if len(similar) >= MIN_COMPS:
                within = similar
        if len(within) >= MIN_COMPS or radius == RADII_KM[-1]:
            break

    out["radius_km"] = radius
    out["n"] = len(within)
    if not within:
        out["note"] = "no comparable listings stored yet"
        return out

    values = sorted(c[1] for c in within)
    med = median(values)
    out["median_per_m2"] = round(med, 2)
    if len(values) >= 4:
        q1, _, q3 = quantiles(values, n=4)
        out["iqr_per_m2"] = [round(q1, 2), round(q3, 2)]
    if listing.living_area_m2:
        out["expected_price"] = int(round(med * listing.living_area_m2))
        own = listing.price / listing.living_area_m2
        out["own_per_m2"] = round(own, 2)
        # Share of comps cheaper per m² than this one: 0.2 means cheaper than
        # 80% of the neighbourhood.
        out["percentile"] = round(sum(1 for v in values if v < own) / len(values), 2)
    out["unit"] = "CHF/m² per month" if offer == "rent" else "CHF/m²"
    return out


def market_text(market: dict | None, listing: Listing) -> str:
    if not market or not market.get("n"):
        return f"Market comparables: none yet ({(market or {}).get('note', 'no data')})."
    lines = [
        f"Market comparables: {market['n']} similar listings within {market['radius_km']} km",
        f"Median {market['median_per_m2']} {market['unit']}"
        + (f", interquartile range {market['iqr_per_m2'][0]}–{market['iqr_per_m2'][1]}"
           if market.get("iqr_per_m2") else ""),
    ]
    if market.get("expected_price"):
        lines.append(
            f"At the median, this size would cost {market['expected_price']} CHF; "
            f"it asks {listing.price} CHF ({market['own_per_m2']} per m²), "
            f"cheaper per m² than {round((1 - market['percentile']) * 100)}% of comparables")
    if market["n"] < 3:
        lines.append("Very few comparables: treat the median as weak evidence.")
    return "\n".join(lines)
