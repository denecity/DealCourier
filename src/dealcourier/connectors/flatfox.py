"""flatfox.ch through its public JSON API.

Two steps per area. `/api/v1/pin/` is the map endpoint: one cheap request per
category returns up to 400 (pk, lat, lon, price) tuples inside a bounding box.
Pins outside the search circle or already known are dropped, and only the
remainder is fetched in full through `/api/v1/public-listing/?pk=..&pk=..`.
So a steady-state query costs one request per category plus one per batch of
genuinely new listings.

Flatfox republishes a large share of Homegate/ImmoScout24 inventory (those
rows carry an `smg_id`), which is how those bot-protected portals are covered.
"""

import math
from datetime import datetime

from dealcourier.connectors.base import Connector, Query, Sighting, iso
from dealcourier.geo import haversine_km

BASE = "https://flatfox.ch"
PIN_LIMIT = 400
DETAIL_BATCH = 40
MAX_SUBDIVIDE_DEPTH = 2

# Our category -> flatfox object_category values to query.
CATEGORY_QUERY = {"apartment": ["APARTMENT"], "house": ["HOUSE"], "room": ["SHARED"]}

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


def bbox(area: dict) -> dict[str, float]:
    dlat = area["radius_km"] / 111.0
    dlon = area["radius_km"] / (111.0 * max(math.cos(math.radians(area["lat"])), 0.2))
    return {
        "north": round(area["lat"] + dlat, 6), "south": round(area["lat"] - dlat, 6),
        "east": round(area["lon"] + dlon, 6), "west": round(area["lon"] - dlon, 6),
    }


def subdivide(box: dict[str, float]) -> list[dict[str, float]]:
    """Split a saturated bounding box into four quadrants."""
    mid_lat = round((box["north"] + box["south"]) / 2, 6)
    mid_lon = round((box["east"] + box["west"]) / 2, 6)
    return [
        {"north": box["north"], "south": mid_lat, "east": mid_lon, "west": box["west"]},
        {"north": box["north"], "south": mid_lat, "east": box["east"], "west": mid_lon},
        {"north": mid_lat, "south": box["south"], "east": mid_lon, "west": box["west"]},
        {"north": mid_lat, "south": box["south"], "east": box["east"], "west": mid_lon},
    ]


def category_of(object_category: str | None, object_type: str | None) -> str:
    if object_category == "SHARED" or object_type in ("SINGLE_ROOM", "SHARED_FLAT"):
        return "room"
    if object_category in ("APARTMENT", "HOUSE"):
        return object_category.lower()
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
    return BASE + url if url and url.startswith("/") else url


def monthly(price: float | None, unit: str | None) -> float | None:
    """Flatfox quotes most rents monthly, a few weekly or yearly."""
    if price is None:
        return None
    return {"weekly": price * 52 / 12, "yearly": price / 12}.get(unit or "monthly", price)


class Flatfox(Connector):
    name = "flatfox"
    country, currency = "CH", "CHF"
    query_types = {"area"}
    # A public JSON API, but one area query is a pin list plus detail batches.
    min_gap, max_per_hour = 2.0, 120

    def __init__(self, timeout: int | None = None):
        super().__init__(timeout)
        self._client.headers["Accept"] = "application/json"

    def _fetch(self, query: Query) -> list[Sighting]:
        area, filters = query.value, query.filters
        known = filters.get("known_ids") or set()
        wanted: dict[int, None] = {}
        present, complete = set(), True
        for category in filters.get("categories") or ["apartment"]:
            for object_category in CATEGORY_QUERY.get(category, []):
                self._pins_complete: bool | None = None
                pins = self._pins(area, filters, object_category)
                cat_complete = (len(pins) < PIN_LIMIT) if self._pins_complete is None else self._pins_complete
                complete = complete and cat_complete
                for pin in pins:
                    pk = pin.get("pk")
                    lat, lon = pin.get("latitude"), pin.get("longitude")
                    if pk is None or lat is not None and lon is not None and \
                            haversine_km(area["lat"], area["lon"], lat, lon) > area["radius_km"]:
                        continue
                    present.add(str(pk))
                    # Not fetched while only Flatfox premium members can
                    # contact the advertiser: when the period ends the pin
                    # looks new, and the listing is judged and alerted at the
                    # moment you can act on it.
                    if str(pk) in known or priority_active(pin.get("flatfox_priority_exclusive_until")):
                        continue
                    wanted[pk] = None
        # A capped pin list may have left listings out, so absence means nothing.
        self._present = present if complete else None
        pks = list(wanted)
        return [s for start in range(0, len(pks), DETAIL_BATCH)
                for s in map(self.parse, self._details(pks[start:start + DETAIL_BATCH])) if s]

    def _pins_box(self, box: dict[str, float], filters: dict, object_category: str) -> list[dict]:
        params = {**box, "max_count": PIN_LIMIT, "object_category": object_category,
                  "offer_type": "SALE" if filters.get("offer_type") == "buy" else "RENT"}
        # Loose bound only: the pin price is the display price, which for a
        # few listings is net rather than gross. The prefilter is exact.
        if filters.get("price_max"):
            params["max_price"] = int(filters["price_max"] * 1.1)
        response = self._get(f"{BASE}/api/v1/pin/", params=params)
        if response is None:
            return []
        pins = response.json()
        if not isinstance(pins, list):
            self._fail("format", "pin endpoint did not return a list")
            return []
        return pins

    def _pins_for_box(self, box: dict[str, float], filters: dict, object_category: str,
                      label: str = "", depth: int = 0) -> tuple[list[dict], bool]:
        pins = self._pins_box(box, filters, object_category)
        if len(pins) < PIN_LIMIT:
            return pins, True
        if depth >= MAX_SUBDIVIDE_DEPTH:
            self.logger.info(f"flatfox: {label} hit the {PIN_LIMIT}-pin cap for "
                             f"{object_category} at depth {depth}; a smaller radius would see everything")
            return pins, False
        merged: dict[int, dict] = {}
        complete = True
        for sub in subdivide(box):
            sub_pins, sub_complete = self._pins_for_box(sub, filters, object_category, label, depth + 1)
            complete = complete and sub_complete
            for pin in sub_pins:
                pk = pin.get("pk")
                if pk is not None:
                    merged[pk] = pin
        return list(merged.values()), complete

    def _pins(self, area: dict, filters: dict, object_category: str) -> list[dict]:
        pins, self._pins_complete = self._pins_for_box(
            bbox(area), filters, object_category, area.get("label") or "")
        return pins

    def _details(self, pks: list[int]) -> list[dict]:
        params = [("pk", pk) for pk in pks] + [("expand", "images"), ("limit", len(pks))]
        response = self._get(f"{BASE}/api/v1/public-listing/", params=params)
        return (response.json().get("results") or []) if response is not None else []

    def parse(self, r: dict) -> Sighting | None:
        pk = r.get("pk")
        if pk is None:
            return None
        offer = "buy" if r.get("offer_type") == "SALE" else "rent"
        price = (r.get("rent_gross") or monthly(r.get("price_display"), r.get("price_unit"))
                 if offer == "rent" else r.get("price_display"))
        if not price:
            return None

        # Unexpanded relations come back as bare ids, so check the type rather
        # than trusting `expand` to have applied to every field.
        gallery = [img for img in r.get("images") or [] if isinstance(img, dict)]
        images = [absolute(img["url"]) for img in gallery if img.get("url")]
        cover = r.get("cover_image") if isinstance(r.get("cover_image"), dict) else (
            gallery[0] if gallery else {})
        try:
            rooms = float(r["number_of_rooms"]) if r.get("number_of_rooms") else None
        except (TypeError, ValueError):
            rooms = None
        area_m2 = r.get("surface_living") or r.get("space_display")
        agency = r.get("agency") if isinstance(r.get("agency"), dict) else {}
        category = category_of(r.get("object_category"), r.get("object_type"))
        title = r.get("description_title") or r.get("public_title") or r.get("short_title") or "Flatfox listing"

        return self.sighting(
            source_id=str(pk), title=title.strip(), text=r.get("description") or "",
            price=int(round(float(price))), price_period="month" if offer == "rent" else "once",
            url=BASE + (r.get("url") or f"/{pk}/"),
            lat=r.get("latitude"), lon=r.get("longitude"),
            geo_precision="exact" if r.get("latitude") else None,
            postcode=str(r["zipcode"]) if r.get("zipcode") else None, place=r.get("city"),
            address=r.get("public_address"), images=images,
            attributes={
                "offer_type": offer, "category": category, "object_type": r.get("object_type"),
                "rooms": rooms, "living_area_m2": float(area_m2) if area_m2 else None,
                "seller": agency.get("name"), "listed_at": iso(r.get("published")),
                "thumbnail": absolute(cover.get("url_listing_search")) or (images[0] if images else None),
                "rent_net": r.get("rent_net"), "rent_charges": r.get("rent_charges"),
                "floor": r.get("floor"), "year_built": r.get("year_built"),
                "year_renovated": r.get("year_renovated"),
                "available_from": "immediately" if r.get("moving_date_type") == "imm" else r.get("moving_date"),
                "is_temporary": bool(r.get("is_temporary")),
                "is_furnished": bool(r.get("is_furnished")),
                "features": sorted({ours for attr in r.get("attributes") or []
                                    for ours in FEATURE_MAP.get(attr.get("name"), [])}),
                "smg_id": r.get("smg_id") or None,
                "priority_until": r.get("flatfox_priority_exclusive_until") or None,
                "source_note": "flatfox public API",
            },
        )
