"""What a property hunt is looking for, and the checks that need no AI.

The criteria live as JSON on `SearchItem.property_criteria` so the shape can
grow without a migration each time. Everything reads them through
`Criteria.from_item`, which fills defaults and drops junk, so no caller has to
guard against a missing key or a string where a number belongs.
"""

import math
import re
from dataclasses import asdict, dataclass, field

OFFER_TYPES = ("rent", "buy")
CATEGORIES = ("apartment", "house", "room")

# The must-have vocabulary. Each source maps its own attribute names onto
# these; a feature a source never reports is simply unknown for its listings.
FEATURES = (
    "balcony", "lift", "parking", "dishwasher", "washing_machine",
    "pets_allowed", "garden", "view", "wheelchair", "minergie",
)

PRIORITY_REASON = "Flatfox premium members only"

# What a portal alert's own filters can promise about what it sends.
ALERT_GUARANTEES = ("balcony", "not_ground_floor")

# ÖV-Güteklassen, best first. Anything outside a class (rural) ranks below D.
OEV_CLASSES = ("A", "B", "C", "D")


@dataclass
class Area:
    label: str
    lat: float
    lon: float
    radius_km: float = 5.0
    # RealAdvisor addresses places by slug ("stadt-winterthur",
    # "8304-wallisellen", "kanton-zug"). Derived from the nearest postcode when
    # left empty; set it when the derived one is wrong.
    realadvisor_slug: str | None = None


@dataclass
class Anchor:
    """A place that matters: work, university, partner, the climbing gym."""

    label: str
    lat: float
    lon: float
    max_minutes: float | None = None
    weight: float = 1.0


@dataclass
class Criteria:
    offer_type: str = "rent"
    categories: list[str] = field(default_factory=lambda: ["apartment"])
    areas: list[Area] = field(default_factory=list)
    rooms_min: float | None = None
    rooms_max: float | None = None
    price_min: int | None = None
    price_max: int | None = None
    area_min: float | None = None
    area_max: float | None = None
    features: list[str] = field(default_factory=list)
    exclude_temporary: bool = True
    exclude_furnished: bool = False
    anchors: list[Anchor] = field(default_factory=list)
    max_road_noise_db: float | None = None
    min_oev_class: str | None = None
    image_analysis: bool = True
    # What this hunt's Homegate/Comparis alert filters already guarantee for
    # listings arriving by email ("balcony", "not_ground_floor"). The emails
    # carry no features or floor, so without this every alert listing would
    # be judged "balcony unknown".
    alert_guarantees: list[str] = field(default_factory=list)
    min_score: float | None = 60

    @classmethod
    def from_dict(cls, data: dict | None) -> "Criteria":
        data = data or {}
        c = cls()
        if data.get("offer_type") in OFFER_TYPES:
            c.offer_type = data["offer_type"]
        cats = [x for x in (data.get("categories") or []) if x in CATEGORIES]
        if cats:
            c.categories = cats
        c.areas = [a for a in (_area(x) for x in data.get("areas") or []) if a]
        c.anchors = [a for a in (_anchor(x) for x in data.get("anchors") or []) if a]
        for key in ("rooms_min", "rooms_max", "area_min", "area_max",
                    "max_road_noise_db", "min_score"):
            if key in data:
                setattr(c, key, _num(data.get(key)))
        for key in ("price_min", "price_max"):
            value = _num(data.get(key))
            setattr(c, key, int(value) if value is not None else None)
        c.features = [f for f in (data.get("features") or []) if f in FEATURES]
        c.alert_guarantees = [g for g in (data.get("alert_guarantees") or [])
                              if g in ALERT_GUARANTEES]
        for key in ("exclude_temporary", "exclude_furnished", "image_analysis"):
            if key in data:
                setattr(c, key, bool(data[key]))
        oev = str(data.get("min_oev_class") or "").upper()
        c.min_oev_class = oev if oev in OEV_CLASSES else None
        return c

    @classmethod
    def from_item(cls, item) -> "Criteria":
        return cls.from_dict(getattr(item, "property_criteria", None))

    def to_dict(self) -> dict:
        return asdict(self)


def _num(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _area(raw) -> Area | None:
    if not isinstance(raw, dict):
        return None
    lat, lon = _num(raw.get("lat")), _num(raw.get("lon"))
    if lat is None or lon is None:
        return None
    radius = _num(raw.get("radius_km"))
    return Area(
        label=str(raw.get("label") or f"{lat:.3f}, {lon:.3f}"),
        lat=lat, lon=lon,
        radius_km=min(max(radius if radius is not None else 5.0, 0.5), 60.0),
        realadvisor_slug=(raw.get("realadvisor_slug") or None),
    )


def _anchor(raw) -> Anchor | None:
    if not isinstance(raw, dict):
        return None
    lat, lon = _num(raw.get("lat")), _num(raw.get("lon"))
    if lat is None or lon is None:
        return None
    weight = _num(raw.get("weight"))
    return Anchor(
        label=str(raw.get("label") or "Anchor"),
        lat=lat, lon=lon,
        max_minutes=_num(raw.get("max_minutes")),
        weight=weight if weight is not None else 1.0,
    )


def in_any_area(lat: float | None, lon: float | None, areas: list[Area]) -> bool | None:
    """True/False when the point is known, None when it is not."""
    if lat is None or lon is None:
        return None
    if not areas:
        return True
    from dealcourier.distance import haversine_km

    return any(haversine_km(a.lat, a.lon, lat, lon) <= a.radius_km for a in areas)


def prefilter(listing, criteria: Criteria) -> tuple[bool, str | None]:
    """The checks fully determined by scraped fields. No lookups, no tokens.

    Unknown values pass: tutti listings often lack rooms or area until the
    model extracts them, and rejecting on "unknown" would throw away exactly
    the private listings the portals never see. The evaluator re-checks
    whatever it extracts.
    """
    details = listing.property_details or {}
    price = listing.price or 0

    if details.get("offer_type") and details["offer_type"] != criteria.offer_type:
        return False, f"offer type {details['offer_type']}, hunting {criteria.offer_type}"
    category = details.get("category")
    if category and category not in criteria.categories:
        return False, f"category {category} not in {', '.join(criteria.categories)}"
    if "room" not in criteria.categories and looks_shared(listing):
        return False, "room in a shared flat"

    if price <= 0:
        return False, "no price"
    if criteria.price_min is not None and price < criteria.price_min:
        return False, f"price {price} below {criteria.price_min}"
    if criteria.price_max is not None and price > criteria.price_max:
        return False, f"price {price} above {criteria.price_max}"

    ok, reason = check_size(listing.rooms, listing.living_area_m2, criteria)
    if not ok:
        return False, reason

    # Contactable by Flatfox premium members only, for now. The reason text is
    # matched by scrape.release_priority(), which re-judges these once the
    # period ends -- keep the prefix in step.
    from dealcourier.realestate.sources.flatfox import priority_active

    if priority_active(details.get("priority_until")):
        return False, f"{PRIORITY_REASON} until {details['priority_until'][:10]}"

    if criteria.exclude_temporary and (details.get("is_temporary") or looks_temporary(listing)):
        return False, "temporary / sublet"
    if criteria.exclude_furnished and details.get("is_furnished"):
        return False, "furnished"

    inside = in_any_area(listing.latitude, listing.longitude, criteria.areas)
    if inside is False:
        return False, "outside every search area"

    # Must-have features are deliberately NOT checked here. Advertisers tick
    # attribute boxes unreliably, and a balcony mentioned only in the text or
    # visible only in the photos is still a balcony -- the evaluator answers
    # each must-have as a filter question with all three as evidence.
    return True, None


# Sublets and fixed-term lets, in the words advertisers actually use. The
# portals' own "temporary" flag is set by the advertiser and often isn't, so
# the text is checked for every source. "unbefristet" (open-ended) must not
# match: \b keeps "un" out, and the lookbehind keeps out "nicht befristet".
_TEMPORARY_TEXT = re.compile(
    r"(?<!nicht )\b(befristet|untermiete|zwischenmiete|sous-location|"
    r"location temporaire|sublet|temporary (?:rental|let))",
    re.I,
)


# Rooms in a shared flat, which flatfox and tutti often file as "apartment".
_SHARED_TEXT = re.compile(
    r"\b(wg[- ]?zimmer|zimmer in (?:einer |unserer )?wg|in (?:einer |unserer )?wg\b|"
    r"mitbewohner|shared (?:flat|apartment)|flatshare|room in (?:a |our )?shared|"
    r"colocation|chambre (?:en|dans une) colocation)",
    re.I,
)


def looks_shared(listing) -> bool:
    return bool(_SHARED_TEXT.search(f"{listing.title or ''}\n{(listing.description or '')[:400]}"))


def looks_temporary(listing) -> bool:
    # Title plus the start of the text: a long description can mention a
    # "befristeter Parkplatz" deep down without the flat being temporary.
    text = f"{listing.title or ''}\n{(listing.description or '')[:600]}"
    return bool(_TEMPORARY_TEXT.search(text))


def check_size(rooms: float | None, area: float | None, criteria: Criteria) -> tuple[bool, str | None]:
    if rooms is not None:
        if criteria.rooms_min is not None and rooms < criteria.rooms_min:
            return False, f"{rooms:g} rooms below {criteria.rooms_min:g}"
        if criteria.rooms_max is not None and rooms > criteria.rooms_max:
            return False, f"{rooms:g} rooms above {criteria.rooms_max:g}"
    if area is not None:
        if criteria.area_min is not None and area < criteria.area_min:
            return False, f"{area:g} m² below {criteria.area_min:g}"
        if criteria.area_max is not None and area > criteria.area_max:
            return False, f"{area:g} m² above {criteria.area_max:g}"
    return True, None


def location_limits(report: dict | None, criteria: Criteria) -> tuple[bool, str | None]:
    """Hard limits that need the location report. Unknown values pass, because
    noise and transit-class data have gaps outside built-up areas."""
    report = report or {}
    noise = report.get("road_noise_db")
    if criteria.max_road_noise_db is not None and noise is not None:
        if noise > criteria.max_road_noise_db:
            return False, f"road noise {noise:.0f} dB above {criteria.max_road_noise_db:.0f}"

    if criteria.min_oev_class:
        cls = report.get("oev_class")
        if "oev_class" in report and report.get("oev_checked"):
            worst_ok = OEV_CLASSES.index(criteria.min_oev_class)
            if cls is None or cls not in OEV_CLASSES or OEV_CLASSES.index(cls) > worst_ok:
                return False, f"transit class {cls or 'none'} worse than {criteria.min_oev_class}"

    for commute in report.get("commutes") or []:
        limit = commute.get("max_minutes")
        minutes = commute.get("minutes")
        if limit is not None and minutes is not None and minutes > limit:
            return False, f"{commute.get('label')} {minutes:.0f} min, limit {limit:.0f}"
    return True, None
