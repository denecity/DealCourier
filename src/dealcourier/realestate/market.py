"""Local market comparables from what has already been scraped.

The fair-price estimate is anchored here rather than in the model's memory of
rents, which is neither local nor current. Comparables are stored
listings of the same offer type and category near the same point, priced per
square metre, so a 45 m² flat and a 90 m² flat compare fairly.

The comparison set grows with use: the first cycles of a new hunt have few
comps and say so, and the evaluator caps its confidence accordingly.
"""

from datetime import timedelta
from statistics import median, quantiles

from sqlalchemy import and_, func, select

from dealcourier.db.models import Listing
from dealcourier.geo import haversine_km
from dealcourier.timeutil import utc_now

RADII_KM = (1.5, 3.0, 6.0)
MIN_COMPS = 8
LOOKBACK_DAYS = 180
MIN_AREA_M2 = 15


def plausible(per_m2: list[float]) -> tuple[float, float]:
    """Bounds that cut data-entry errors and mislabelled parking, which would
    drag a median. In any market and currency, a real home is priced per m²
    within a factor of four of the typical one."""
    middle = median(per_m2)
    return middle / 4, middle * 4


def comparables(session, listing) -> dict:
    """`listing` is a hunt item (db/hunts.Item); comparables are shared listings."""
    offer, category = listing.offer_type, listing.category
    out: dict = {"n": 0}
    if listing.lat is None or not offer:
        out["note"] = "no coordinates" if listing.lat is None else "unknown offer type"
        return out

    # A bounding box on the indexed lat/lon columns first, the exact circle in
    # Python after: cheap even with years of listings.
    widest = RADII_KM[-1]
    dlat = widest / 111.0
    dlon = widest / 75.0  # cos(47°) * 111, conservative for all of Switzerland
    def attr(key):
        return func.json_extract(Listing.attributes, f"$.{key}")

    rows = session.execute(
        select(Listing.lat, Listing.lon, Listing.price, attr("living_area_m2").label("area"),
               attr("rooms").label("rooms"), attr("offer_type").label("offer"),
               attr("category").label("category"))
        .where(and_(
            Listing.id != listing.id,
            # One vote per flat, however many sources list it.
            (Listing.entity_id.is_(None)) | (Listing.entity_id == Listing.id),
            Listing.lat.between(listing.lat - dlat, listing.lat + dlat),
            Listing.lon.between(listing.lon - dlon, listing.lon + dlon),
            # Below this it is a parking space, a storage room or a typo.
            attr("living_area_m2") >= MIN_AREA_M2,
            Listing.price > 0,
            Listing.currency == listing.currency,
            Listing.first_seen >= utc_now() - timedelta(days=LOOKBACK_DAYS),
        ))
    ).all()

    candidates = []
    for row in rows:
        if row.offer != offer or row.category != category:
            continue
        distance = haversine_km(listing.lat, listing.lon, row.lat, row.lon)
        candidates.append((distance, row.price / row.area, row.rooms))
    if candidates:
        low, high = plausible([c[1] for c in candidates])
        candidates = [c for c in candidates if low <= c[1] <= high]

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
    out["unit"] = f"{listing.currency}/m²" + (" per month" if offer == "rent" else "")
    return out


def market_text(market: dict | None, listing, asking: bool = True) -> str:
    """`asking=False` for the judge, which values a listing without its price."""
    if not market or not market.get("n"):
        return f"Market comparables: none yet ({(market or {}).get('note', 'no data')})."
    lines = [
        f"Market comparables: {market['n']} similar listings within {market['radius_km']} km",
        f"Median {market['median_per_m2']} {market['unit']}"
        + (f", interquartile range {market['iqr_per_m2'][0]}–{market['iqr_per_m2'][1]}"
           if market.get("iqr_per_m2") else ""),
    ]
    if market.get("expected_price") and not asking:
        lines.append(f"At the median, this size would cost {market['expected_price']} {listing.currency}")
    elif market.get("expected_price"):
        lines.append(
            f"At the median, this size would cost {market['expected_price']} {listing.currency}; "
            f"it asks {listing.price} {listing.currency} ({market['own_per_m2']} per m²), "
            f"cheaper per m² than {round((1 - market['percentile']) * 100)}% of comparables")
    if market["n"] < 3:
        lines.append("Very few comparables: treat the median as weak evidence.")
    return "\n".join(lines)
