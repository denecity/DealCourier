"""flatfox.ch through its public JSON API.

Two steps per area. `/api/v1/pin/` is the map endpoint: one cheap request per
category returns up to 400 (pk, lat, lon, price) tuples inside a bounding box.
Pins outside the search circle or already stored are dropped, and only the
remainder is fetched in full through `/api/v1/public-listing/?pk=..&pk=..`.
So a steady-state cycle over an area costs one request per category plus
one per batch of genuinely new listings.

Flatfox republishes a large share of Homegate/ImmoScout24 inventory (those
rows carry an `smg_id`), which is how those bot-protected portals are covered.
"""

import math
from datetime import datetime

from dealcourier.config import get_config
from dealcourier.distance import haversine_km
from dealcourier.realestate.criteria import Area, Criteria
from dealcourier.realestate.sources.base import PropertySource
from dealcourier.scrapers.base import RawListing

BASE = "https://flatfox.ch"
PIN_LIMIT = 400
DETAIL_BATCH = 40

# Our category -> flatfox object_category values to query.
CATEGORY_QUERY = {
    "apartment": ["APARTMENT"],
    "house": ["HOUSE"],
    "room": ["SHARED"],
}

FEATURE_MAP = {
    "balconygarden": ["balcony"],
    "lift": ["lift"],
    "parkingspace": ["parking"],
    "garage": ["parking"],
    "dishwasher": ["dishwasher"],
    "washingmachine": ["washing_machine"],
    "petsallowed": ["pets_allowed"],
    "view": ["view"],
    "accessiblewithwheelchair": ["wheelchair"],
    "minergie": ["minergie"],
}


def bbox(area: Area) -> dict[str, float]:
    dlat = area.radius_km / 111.0
    dlon = area.radius_km / (111.0 * max(math.cos(math.radians(area.lat)), 0.2))
    return {
        "north": round(area.lat + dlat, 6), "south": round(area.lat - dlat, 6),
        "east": round(area.lon + dlon, 6), "west": round(area.lon - dlon, 6),
    }


def category_of(object_category: str | None, object_type: str | None) -> str:
    if object_category == "SHARED" or object_type in ("SINGLE_ROOM", "SHARED_FLAT"):
        return "room"
    if object_category == "APARTMENT":
        return "apartment"
    if object_category == "HOUSE":
        return "house"
    return (object_category or "other").lower()


def priority_active(until: str | None, now: datetime | None = None) -> bool:
    """Is a listing still in its "Flatfox Priority" period?

    Flatfox gives paying members first access: until this timestamp the
    contact form is blocked for everyone else (`setupContactFormBlocker` on
    the listing page). Roughly half of Zürich listings carry one, typically
    for about two weeks after publication.
    """
    if not until:
        return False
    try:
        end = datetime.fromisoformat(until)
    except (TypeError, ValueError):
        return False
    if now is None:
        now = datetime.now(end.tzinfo) if end.tzinfo else datetime.now()
    return end > now


def absolute(url: str | None) -> str | None:
    """Some image URLs come back site-relative ("/thumb/ff/..."), which a
    browser would resolve against the dashboard's own origin."""
    if url and url.startswith("/"):
        return BASE + url
    return url


def monthly(price: float | None, unit: str | None) -> float | None:
    """Flatfox quotes most rents monthly, a few weekly or yearly."""
    if price is None:
        return None
    return {
        "weekly": price * 52 / 12,
        "yearly": price / 12,
    }.get(unit or "monthly", price)


class FlatfoxSource(PropertySource):
    platform = "flatfox"

    def __init__(self, timeout: int = 30):
        super().__init__(timeout)
        self.delay = get_config().flatfox_delay_seconds
        self._client.headers["Accept"] = "application/json"

    def search_area(self, area: Area, criteria: Criteria, seen: set[str]) -> list[RawListing]:
        wanted: dict[int, None] = {}
        for category in criteria.categories:
            for object_category in CATEGORY_QUERY.get(category, []):
                for pin in self._pins(area, criteria, object_category):
                    pk = pin.get("pk")
                    if pk is None or str(pk) in seen:
                        continue
                    # Not stored while only Flatfox premium members can
                    # contact the advertiser. Left out of `seen` on purpose:
                    # when the period ends the pin looks new, and the listing
                    # is judged and alerted at the moment you can act on it.
                    if priority_active(pin.get("flatfox_priority_exclusive_until")):
                        continue
                    lat, lon = pin.get("latitude"), pin.get("longitude")
                    if lat is not None and lon is not None and \
                            haversine_km(area.lat, area.lon, lat, lon) > area.radius_km:
                        continue
                    wanted[pk] = None

        results: list[RawListing] = []
        pks = list(wanted)
        for start in range(0, len(pks), DETAIL_BATCH):
            for record in self._details(pks[start:start + DETAIL_BATCH]):
                listing = self.parse(record)
                if listing is not None:
                    results.append(listing)
        return results

    def _pins(self, area: Area, criteria: Criteria, object_category: str) -> list[dict]:
        params = {
            **bbox(area),
            "max_count": PIN_LIMIT,
            "offer_type": "SALE" if criteria.offer_type == "buy" else "RENT",
            "object_category": object_category,
        }
        # Loose bounds only: the pin price is the display price, which for a
        # few listings is net rather than gross. The prefilter is exact.
        if criteria.price_max:
            params["max_price"] = int(criteria.price_max * 1.1)
        response = self._get(f"{BASE}/api/v1/pin/", params=params)
        if response is None:
            return []
        try:
            pins = response.json()
        except ValueError:
            return []
        if isinstance(pins, list) and len(pins) >= PIN_LIMIT:
            self.logger.info(
                f"flatfox: {area.label} hit the {PIN_LIMIT}-pin cap for "
                f"{object_category}; a smaller radius would see everything"
            )
        return pins if isinstance(pins, list) else []

    def _details(self, pks: list[int]) -> list[dict]:
        params = [("pk", pk) for pk in pks] + [("expand", "images"), ("limit", len(pks))]
        response = self._get(f"{BASE}/api/v1/public-listing/", params=params)
        if response is None:
            return []
        try:
            return response.json().get("results") or []
        except (ValueError, AttributeError):
            return []

    def parse(self, r: dict) -> RawListing | None:
        pk = r.get("pk")
        if pk is None:
            return None
        offer = "buy" if r.get("offer_type") == "SALE" else "rent"
        if offer == "rent":
            price = r.get("rent_gross") or monthly(r.get("price_display"), r.get("price_unit"))
        else:
            price = r.get("price_display")
        if not price:
            return None

        features = sorted({
            ours for attr in r.get("attributes") or []
            for ours in FEATURE_MAP.get(attr.get("name"), [])
        })
        # Unexpanded relations come back as bare ids, so check the type rather
        # than trusting `expand` to have applied to every field.
        gallery = [img for img in r.get("images") or [] if isinstance(img, dict)]
        images = [absolute(img["url"]) for img in gallery if img.get("url")]
        cover_record = r.get("cover_image") if isinstance(r.get("cover_image"), dict) else (
            gallery[0] if gallery else {})
        cover = absolute(cover_record.get("url_listing_search"))

        try:
            rooms = float(r["number_of_rooms"]) if r.get("number_of_rooms") else None
        except (TypeError, ValueError):
            rooms = None
        area_m2 = r.get("surface_living") or r.get("space_display")

        listed_at = None
        if r.get("published"):
            try:
                listed_at = datetime.fromisoformat(r["published"])
            except ValueError:
                pass

        title = (r.get("description_title") or r.get("public_title")
                 or r.get("short_title") or "Flatfox listing")
        available = "immediately" if r.get("moving_date_type") == "imm" else r.get("moving_date")
        agency = (r.get("agency") or {}) if isinstance(r.get("agency"), dict) else {}

        return RawListing(
            platform=self.platform,
            platform_id=str(pk),
            title=title.strip(),
            description=r.get("description") or "",
            category=category_of(r.get("object_category"), r.get("object_type")),
            price=int(round(float(price))),
            url=BASE + (r.get("url") or f"/{pk}/"),
            image_url=cover or (images[0] if images else None),
            seller_name=agency.get("name"),
            postcode=str(r["zipcode"]) if r.get("zipcode") else None,
            location=r.get("city"),
            listed_at=listed_at,
            latitude=r.get("latitude"),
            longitude=r.get("longitude"),
            geo_precision="exact" if r.get("latitude") else None,
            rooms=rooms,
            living_area_m2=float(area_m2) if area_m2 else None,
            image_urls=images,
            property_details={
                "offer_type": offer,
                "category": category_of(r.get("object_category"), r.get("object_type")),
                "object_type": r.get("object_type"),
                "rent_net": r.get("rent_net"),
                "rent_charges": r.get("rent_charges"),
                "floor": r.get("floor"),
                "year_built": r.get("year_built"),
                "year_renovated": r.get("year_renovated"),
                "available_from": available,
                "is_temporary": bool(r.get("is_temporary")),
                "is_furnished": bool(r.get("is_furnished")),
                "address": r.get("public_address"),
                "features": features,
                "smg_id": r.get("smg_id") or None,
                "priority_until": r.get("flatfox_priority_exclusive_until") or None,
                "source_note": "flatfox public API",
            },
        )
