"""A hunt's pipeline configuration: which components run, its scope checks
and its metrics (pipeline/metrics).

Generators, components and metrics are written into `config` when the hunt
is created (pipeline/presets); the markers the model answers, the ratings the
judge gives and their weights are read off the metrics.
Place criteria live as JSON on `SearchItem.property_criteria` so the shape
can grow without a migration each time; everything reads them through
`Criteria.from_item`, which fills defaults and drops junk, so no caller has to
guard against a missing key or a string where a number belongs.
"""

import json
import math
import zlib
from dataclasses import asdict, dataclass, field

from dealcourier.db import hunts

OFFER_TYPES = ("rent", "buy")
CATEGORIES = ("apartment", "house", "room")

# What a portal alert's own filters can promise about what it sends, as the
# judge reads it.
ALERT_GUARANTEES = {"balcony": "has a balcony", "not_ground_floor": "is not on the ground floor"}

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
    # The owner's place this anchor points at; stored criteria keep only the
    # reference (users.anchor_refs) and readers get it filled in here.
    place_id: int | None = None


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
    exclude_temporary: bool = True
    exclude_furnished: bool = False
    anchors: list[Anchor] = field(default_factory=list)
    max_road_noise_db: float | None = None
    min_oev_class: str | None = None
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
        anchors = data.get("anchors") or []
        if any(isinstance(a, dict) and "place_id" in a for a in anchors):
            from dealcourier.users import expand_anchors

            anchors = expand_anchors(anchors)
        c.anchors = [a for a in (_anchor(x) for x in anchors) if a]
        for key in ("rooms_min", "rooms_max", "area_min", "area_max",
                    "max_road_noise_db", "min_score"):
            if key in data:
                setattr(c, key, _num(data.get(key)))
        for key in ("price_min", "price_max"):
            value = _num(data.get(key))
            setattr(c, key, int(value) if value is not None else None)
        c.alert_guarantees = [g for g in (data.get("alert_guarantees") or [])
                              if g in ALERT_GUARANTEES]
        for key in ("exclude_temporary", "exclude_furnished"):
            if key in data:
                setattr(c, key, bool(data[key]))
        oev = str(data.get("min_oev_class") or "").upper()
        c.min_oev_class = oev if oev in OEV_CLASSES else None
        return c

    @classmethod
    def from_item(cls, item) -> "Criteria":
        """The hunt's criteria; its price, rooms and area bounds are the
        gates of its `price`, `rooms` and `living_area_m2` metrics, which
        the searches and the judge's brief read from here."""
        c = cls.from_dict(getattr(item, "property_criteria", None))
        if "metrics" in (getattr(item, "config", None) or {}):
            from dealcourier.pipeline import metrics

            rules = {m["name"]: m["pass"] or {} for m in metrics.of(item) if m["type"] == "number"}
            for name, low, high in (("price", "price_min", "price_max"), ("rooms", "rooms_min", "rooms_max"),
                                    ("living_area_m2", "area_min", "area_max")):
                bounds = rules.get(name, {})
                setattr(c, low, bounds.get("min"))
                setattr(c, high, bounds.get("max"))
            for key in ("price_min", "price_max"):
                if getattr(c, key) is not None:
                    setattr(c, key, int(getattr(c, key)))
        return c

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
        place_id=raw.get("place_id"),
    )


def in_any_area(lat: float | None, lon: float | None, areas: list[Area]) -> bool | None:
    """True/False when the point is known, None when it is not."""
    if lat is None or lon is None:
        return None
    if not areas:
        return True
    from dealcourier.geo import haversine_km

    return any(haversine_km(a.lat, a.lon, lat, lon) <= a.radius_km for a in areas)


# ─── Markers and ratings: the metrics the model answers ──────────────

# Markers are the asked metrics as the model gets them (v3 §7): a typed
# answer per listing, a hunt column each. `sources` says who may answer,
# tried in this order: the listing's own data, the guarantee of the alert
# that sent it, the model reading the text (ai_extract), the model looking at
# the photos (photo_markers). A "listing" marker is a fact about the listing
# itself, so its answer goes to the shared listing, not a hunt column.
MARKER_TYPES = {"yes/no": "bool", "number": "float", "choice": "str", "text": "text"}
SOURCES = ("listing", "alert", "text", "photos")

def _marker(raw) -> dict | None:
    if not isinstance(raw, dict) or raw.get("type") not in MARKER_TYPES or not raw.get("question"):
        return None
    name = str(raw.get("name") or "")
    sources = [s for s in raw.get("sources") or ["text"] if s in SOURCES]
    # A listing fact may share a listing field's name; a hunt column must not
    # shadow a built-in one.
    if not name.isidentifier() or not sources or (
            "listing" not in sources and (name in hunts.COLUMNS or name.startswith("rating_"))):
        return None
    return {"name": name, "type": raw["type"], "question": str(raw["question"]), "sources": sources,
            "choices": [str(c) for c in raw.get("choices") or []], "require": bool(raw.get("require"))}


def markers(hunt) -> list[dict]:
    """The asked metrics, as the AI components put them to the model."""
    from dealcourier.pipeline import metrics

    return [m for m in (_marker({"name": x["name"], "type": metrics.MARKER_TYPE[x["type"]],
                                 "question": x["ask"], "sources": x["sources"], "choices": x["choices"],
                                 "require": x["pass"] == {"is": True}})
                        for x in metrics.of(hunt) if x["ask"] and x["type"] != "score") if m]


def ratings(hunt) -> list[dict]:
    """The scores the judge gives besides `overall`, which it always gives."""
    from dealcourier.pipeline import metrics

    return [{"name": m["name"], "question": m["ask"], "weight": m["weight"]}
            for m in metrics.of(hunt) if m["type"] == "score" and m["name"] != "overall"]


def weights(hunt) -> dict[str, float]:
    """Score name -> weight in the rank (D8); `overall` counts only while it
    is one of the hunt's scores."""
    from dealcourier.pipeline import metrics

    return {m["name"]: m["weight"] for m in metrics.of(hunt) if m["type"] == "score"}


def passing(hunt) -> dict:
    """What a pass takes: `config["decide"]` = {target_per_day, min_rank}.
    Without a target the rank must reach min_rank (a hunt with places
    defaults to its min_score); with one, the calibrated threshold."""
    given = (hunt.config or {}).get("decide") or {}
    min_rank = _num(given["min_rank"]) if "min_rank" in given else (
        Criteria.from_item(hunt).min_score if hunt.property_criteria else None)
    target = _num(given.get("target_per_day"))
    return {"target_per_day": target if target and target > 0 else None, "min_rank": min_rank}


def models(hunt) -> tuple[str, str]:
    """(text model, vision model) for this hunt: its own, else the global ones (D9)."""
    from dealcourier.config import get_config

    cfg = get_config()
    return hunt.model or cfg.default_model, hunt.vision_model or cfg.vision_model


# ─── Components and rules ────────────────────────────────────────────

# The hunt settings a verdict depends on.
JUDGED = ("property_criteria", "min_price", "max_price", "min_profit", "min_value_factor",
          "max_distance_km", "include_auctions", "include_free", "eval_hint", "knowledge_base",
          "custom_filters", "model", "vision_model")


# Hunt config that does not change a verdict: how the workspace shows it, and
# the v3 markers and ratings a hunt's metrics were made from. The metrics
# count, but without how they look (version).
UNJUDGED = ("hidden_columns", "calibration", "display", "views", "preset", "pre_metrics", "metrics",
            "term_kinds")


# A hunt's configuration is written when it is created (pipeline/presets).
def components(hunt) -> list[str]:
    return (hunt.config or {}).get("components") or []


def generators(hunt) -> list[str]:
    """How listings are asked for: "areas" (by place) and/or "terms"."""
    return (hunt.config or {}).get("generators") or []


def version(hunt) -> int:
    """Changes with the settings that judge a listing, so every judgement says
    which configuration made it (settings apply to new listings only, D10)."""
    # Not the calibrated threshold: it moves daily by itself, and the target
    # behind it is part of `decide`.
    from dealcourier.pipeline import metrics

    settings = {k: getattr(hunt, k) for k in JUDGED} | {
        "components": components(hunt),
        **{k: v for k, v in (hunt.config or {}).items() if k not in UNJUDGED}}
    if "metrics" in (hunt.config or {}):
        settings["metrics"] = metrics.judged(metrics.of(hunt))
    return zlib.crc32(json.dumps(settings, sort_keys=True, default=str).encode())


def rules(hunt) -> dict[str, list[dict]]:
    """The scope checks of each rules component, as data: what keeps a hunt
    to what it searches (its What and Where), not something to tune. Every
    threshold and question is a metric (pipeline/metrics), gated alongside.
    A hunt searching places drops duplicates, other offers and kinds of
    home, rooms in shared flats it does not hunt, and Flatfox's premium-only
    listings; a hunt by search terms has no scope to keep."""
    if (hunt.config or {}).get("rules") is not None:
        return hunt.config["rules"]
    if "areas" not in generators(hunt) or getattr(hunt, "property_criteria", None) is None:
        return {}
    c = Criteria.from_item(hunt)
    listing = [{"check": "duplicate"}, {"check": "offer_type", "is": c.offer_type},
               {"check": "category", "in": c.categories}]
    listing += [] if "room" in c.categories else [{"check": "shared"}]
    return {"rules": listing + [{"check": "premium"}]}
