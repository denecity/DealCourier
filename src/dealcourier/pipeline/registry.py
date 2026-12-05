"""Everything a formula can reference, in one place (docs/mcp-analytics-spec.md §1).

Functions, built-in variables and location-report keys are declared here
once, with their signature, type, the component that produces them and a
line of documentation. The formula evaluator (pipeline/metrics) takes its
functions from here, save-time validation checks names and arguments
against it, and `describe_metric_system` prints it -- so the three cannot
drift apart. A hunt's own names (its metrics, anchors and areas) are
resolved per hunt (`hunt_entries`).

Function implementations take (item, env, *args) and return None when they
cannot answer: a formula over a missing value has no value, never 0.
"""

import math
from dataclasses import dataclass, field

# Gate stages, in pipeline order (pipeline/rules, pipeline/decide).
STAGES = ("rules", "location_rules", "marker_rules", "decide")
# The first gate stage after each component that produces something.
STAGE_AFTER = {"": "rules", "geocode": "rules", "comparables": "location_rules",
               "location_report": "location_rules", "travel": "location_rules",
               "ai_extract": "marker_rules", "photo_markers": "decide", "ai_judge": "decide",
               "decide": "decide"}
OEV = ("A", "B", "C", "D")


@dataclass
class Entry:
    name: str
    kind: str                       # function | variable | report_key
    signature: str
    returns: str                    # type and unit, "?" when it can be null
    doc: str
    example: str
    presets: tuple = ("item", "flat", "job")
    requires: str = ""              # the component that produces it ("" = the listing itself)
    impl: object = None             # functions only
    arity: tuple = (0, 0)           # functions only
    args: tuple = ()                # functions only: per argument "number" | "anchor" | "report_key" | "mode" | "any"
    inputs: frozenset = field(default_factory=frozenset)   # what a function reads, for staging

    @property
    def stage(self) -> str:
        return STAGE_AFTER.get(self.requires, "rules")

    def line(self) -> dict:
        return {"name": self.name, "kind": self.kind, "signature": self.signature,
                "returns": self.returns, "doc": self.doc.split(". ")[0].rstrip(".") + "."}

    def full(self) -> dict:
        return {"name": self.name, "kind": self.kind, "signature": self.signature,
                "returns": self.returns, "doc": self.doc, "example": self.example,
                "presets": list(self.presets), "requires": self.requires or "listing",
                "stage": self.stage}


# ─── Helpers ────────────────────────────────────────────────────────

def number(value) -> float | None:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, str):
        try:
            found = float(value.strip().replace("'", ""))
        except ValueError:
            return None
        return found if math.isfinite(found) else None
    return None


def _read(item, name):
    try:
        return getattr(item, name)
    except AttributeError:
        return None


def _strict(fn):
    def call(item, env, *args):
        numbers = [number(a) for a in args]
        return None if any(n is None for n in numbers) else fn(*numbers)
    return call


def _anchors(env) -> list:
    criteria = getattr(env, "criteria", None)
    return list(criteria.anchors) if criteria is not None else []


def find_anchor(anchors: list, ref):
    """An anchor by place id (int) or exact label (str); None when none matches."""
    if isinstance(ref, bool) or ref is None:
        return None
    if isinstance(ref, (int, float)) and float(ref).is_integer():
        return next((a for a in anchors if a.place_id is not None and int(a.place_id) == int(ref)), None)
    if isinstance(ref, str):
        return next((a for a in anchors if a.label == ref), None)
    return None


def trip(item, env, ref) -> dict | None:
    """The travel component's trip to one anchor, as stored in the location
    report: matched by place id, then by coordinates, then by label (a report
    written before trips carried their place id)."""
    anchor = find_anchor(_anchors(env), ref)
    trips = (_read(item, "geo_report") or {}).get("commutes")
    if anchor is None or not trips:
        return None
    for t in trips:
        if anchor.place_id is not None and t.get("place_id") == anchor.place_id:
            return t
    for t in trips:
        at = t.get("anchor") or []
        if len(at) == 2 and abs(at[0] - anchor.lat) < 1e-5 and abs(at[1] - anchor.lon) < 1e-5:
            return t
    return next((t for t in trips if t.get("label") == anchor.label), None)


# ─── Function implementations ──────────────────────────────────────

def _round(item, env, value, digits=0):
    value, digits = number(value), number(digits)
    return None if value is None or digits is None else round(value, int(min(max(digits, 0), 6)))


def _coalesce(item, env, *args):
    return next((a for a in args if a is not None and a != ""), None)


def _report(item, env, key):
    """A location-report value; a dotted key reads into an object
    ("building.year_built")."""
    value = _read(item, "geo_report") or {}
    for part in str(key).split("."):
        value = value.get(part) if isinstance(value, dict) else None
    return value


def _transit_class(item, env):
    report = _read(item, "geo_report") or {}
    if "oev_class" not in report or not report.get("oev_checked"):
        return None
    return report.get("oev_class") if report.get("oev_class") in OEV else "none"


def _in_areas(item, env):
    from dealcourier.pipeline.config import in_any_area

    criteria = getattr(env, "criteria", None)
    return in_any_area(_read(item, "lat"), _read(item, "lon"), criteria.areas if criteria else [])


def _area_label(item, env):
    from dealcourier.geo import haversine_km

    criteria = getattr(env, "criteria", None)
    lat, lon = _read(item, "lat"), _read(item, "lon")
    if lat is None or lon is None or criteria is None:
        return None
    inside = [(haversine_km(a.lat, a.lon, lat, lon), a.label) for a in criteria.areas
              if haversine_km(a.lat, a.lon, lat, lon) <= a.radius_km]
    return min(inside)[1] if inside else None


def _commutes_ok(item, env):
    trips = (_read(item, "geo_report") or {}).get("commutes")
    if trips is None:
        return None
    return all(c.get("max_minutes") is None or c.get("minutes") is None or c["minutes"] <= c["max_minutes"]
               for c in trips)


def _travel_minutes(item, env, anchor, mode=None):
    t = trip(item, env, anchor)
    return None if t is None else number(t.get("minutes"))


def _travel_transfers(item, env, anchor):
    t = trip(item, env, anchor)
    if t is None or t.get("minutes") is None:
        return None
    return 0.0 if t.get("mode") == "walk" else number(t.get("transfers"))


def _walk_minutes(item, env, anchor):
    t = trip(item, env, anchor)
    if t is None or t.get("minutes") is None:
        return None
    return number(t["minutes"]) if t.get("mode") == "walk" else number(t.get("walk_minutes"))


def _commute_ok(item, env, anchor):
    t = trip(item, env, anchor)
    minutes = None if t is None else number(t.get("minutes"))
    if minutes is None:
        return None
    limit = find_anchor(_anchors(env), anchor).max_minutes
    return True if limit is None else minutes <= limit


def _commute_weighted(item, env):
    total = weights = 0.0
    for a in _anchors(env):
        minutes = _travel_minutes(item, env, a.place_id if a.place_id is not None else a.label)
        if minutes is not None and a.weight:
            total, weights = total + a.weight * minutes, weights + a.weight
    return round(total / weights, 1) if weights else None


def _distance_to(item, env, anchor):
    from dealcourier.geo import haversine_km

    a = find_anchor(_anchors(env), anchor)
    lat, lon = _read(item, "lat"), _read(item, "lon")
    if a is None or lat is None or lon is None:
        return None
    return round(haversine_km(a.lat, a.lon, lat, lon), 2)


def _temporary(item, env):
    from dealcourier.pipeline.rules import temporary

    return temporary(item, {}) is not None


def _buyable(item, env):
    # A hybrid (auction + buy now) is still buyable outright; a source that
    # says nothing about buy-now sells outright.
    return not (_read(item, "auction_end_at") is not None and _read(item, "has_buy_now") is False)


ANCHOR_DOC = ("`anchor` is the anchor's place_id (int) or its exact label (str); "
              "describe_metric_system(hunt_id=...) lists them. ")

FUNCTIONS = [
    Entry("min", "function", "min(x, y, ...) -> number?", "number",
          "Smallest of the arguments; null if any is null.", "min(price, 2000)",
          impl=_strict(min), arity=(1, 20), args=("number",)),
    Entry("max", "function", "max(x, y, ...) -> number?", "number",
          "Largest of the arguments; null if any is null.", "max(rooms - 1, 1)",
          impl=_strict(max), arity=(1, 20), args=("number",)),
    Entry("abs", "function", "abs(x) -> number?", "number", "Absolute value.", "abs(floor - 3)",
          impl=_strict(abs), arity=(1, 1), args=("number",)),
    Entry("round", "function", "round(x, digits?) -> number?", "number",
          "x rounded to `digits` decimals (default 0, at most 6).", "round(price / rooms, 0)",
          impl=_round, arity=(1, 2), args=("number", "number")),
    Entry("coalesce", "function", "coalesce(a, b, ...) -> any?", "type of the first known argument",
          "The first argument that is not null or empty: a default for a missing value.",
          "coalesce(floor, 0)", impl=_coalesce, arity=(1, 20), args=("any",)),
    Entry("known", "function", "known(x) -> bool", "bool",
          "True when x has a value (not null, not empty text).", "known(living_area_m2)",
          impl=lambda item, env, x: x is not None and x != "", arity=(1, 1), args=("any",)),
    Entry("report", "function", "report(key: str) -> any?", "type of the key (see report keys)",
          "A value from the location report. The key must be a registered report key "
          "(kind report_key); a dotted key reads into an object, e.g. \"building.year_built\". "
          "Prefer the typed functions (transit_class, travel_minutes, ...) where one exists.",
          'report("road_noise_db")', presets=("flat",), requires="location_report",
          impl=_report, arity=(1, 1), args=("report_key",), inputs=frozenset({"geo_report"})),
    Entry("transit_class", "function", "transit_class() -> choice?", "A | B | C | D | none",
          "Public-transport quality class (ÖV-Güteklasse) at the point, A best; \"none\" when "
          "the point lies outside every class; null when not checked (location known only to "
          "the postcode).", 'transit_class() in ["A", "B"]', presets=("flat",),
          requires="location_report", impl=_transit_class, inputs=frozenset({"geo_report"})),
    Entry("in_areas", "function", "in_areas() -> bool?", "bool",
          "Whether the listing lies in one of the hunt's search areas (true when the hunt has "
          "none); null without coordinates.", "in_areas()", presets=("flat",),
          impl=_in_areas, inputs=frozenset({"lat"})),
    Entry("area_label", "function", "area_label() -> text?", "text",
          "Label of the search area the listing lies in (the nearest centre when areas "
          "overlap); null outside every area or without coordinates.",
          'area_label() == "West: Altstetten, Hoengg, Albisrieden"', presets=("flat",),
          impl=_area_label, inputs=frozenset({"lat"})),
    Entry("commutes_ok", "function", "commutes_ok() -> bool?", "bool",
          "True when every anchor with a max_minutes is reached within it; null before the "
          "travel component ran.", "commutes_ok()", presets=("flat", "job"), requires="travel",
          impl=_commutes_ok, inputs=frozenset({"commutes"})),
    Entry("commute_ok", "function", "commute_ok(anchor) -> bool?", "bool",
          "Single-anchor commutes_ok(): minutes within that anchor's max_minutes (true when it "
          "has none); null when routing failed. " + ANCHOR_DOC, "commute_ok(2)",
          presets=("flat", "job"), requires="travel", impl=_commute_ok, arity=(1, 1),
          args=("anchor",), inputs=frozenset({"commutes"})),
    Entry("travel_minutes", "function", "travel_minutes(anchor, mode?) -> number?", "number (min)",
          "Door-to-door minutes to the anchor: walk to the nearest stop, the fastest of the "
          "first four connections leaving at 07:45 on the next Tuesday-Thursday "
          "(transport.opendata.ch), walk from the stop (80 m/min). Under 0.9 km it is the "
          "walking time. Outside Switzerland, or when the timetable has no answer, it is an "
          "estimate (report key commutes[].estimated). Null, never 0, when routing failed. "
          "mode may only be \"transit\", the mode the travel component computes. " + ANCHOR_DOC,
          "travel_minutes(2)", presets=("flat", "job"), requires="travel",
          impl=_travel_minutes, arity=(1, 2), args=("anchor", "mode"), inputs=frozenset({"commutes"})),
    Entry("travel_transfers", "function", "travel_transfers(anchor) -> number?", "number",
          "Changes on the chosen connection (0 on foot); null when routing failed or the router "
          "gave none. " + ANCHOR_DOC, "travel_transfers(2) <= 1", presets=("flat", "job"),
          requires="travel", impl=_travel_transfers, arity=(1, 1), args=("anchor",),
          inputs=frozenset({"commutes"})),
    Entry("walk_minutes", "function", "walk_minutes(anchor) -> number?", "number (min)",
          "The walking part of the connection (to and from the stops), or the whole trip when "
          "walking is the way there. " + ANCHOR_DOC, "walk_minutes(3)", presets=("flat", "job"),
          requires="travel", impl=_walk_minutes, arity=(1, 1), args=("anchor",),
          inputs=frozenset({"commutes"})),
    Entry("commute_weighted", "function", "commute_weighted() -> number?", "number (min)",
          "Mean of the anchors' travel minutes weighted by anchor weight, over the anchors "
          "routed; one summary number to pin.", "commute_weighted()", presets=("flat", "job"),
          requires="travel", impl=_commute_weighted, inputs=frozenset({"commutes"})),
    Entry("distance_to", "function", "distance_to(anchor) -> number?", "number (km)",
          "Straight-line km from the listing to the anchor; null without coordinates. "
          + ANCHOR_DOC, "distance_to(2) < 3", presets=("flat", "job"),
          impl=_distance_to, arity=(1, 1), args=("anchor",), inputs=frozenset({"lat"})),
    Entry("temporary", "function", "temporary() -> bool", "bool",
          "Whether the listing is a sublet or fixed-term let, from its flag and the wording of "
          "its title and text.", "not temporary()", presets=("flat",), impl=_temporary,
          inputs=frozenset({"text"})),
    Entry("buyable", "function", "buyable() -> bool", "bool",
          "False only for a pure auction; auction + buy-now and fixed-price listings are "
          "buyable.", "buyable()", presets=("item",), impl=_buyable,
          inputs=frozenset({"auction_end_at"})),
]

# (name, type, requires, presets, doc, example)
_VARIABLES = [
    ("price", "number (listing currency)", "", None,
     "Asking price; per month for rents (price_period).", "price / living_area_m2"),
    ("currency", "text", "", None, "Currency of price, e.g. CHF, EUR.", 'currency == "CHF"'),
    ("price_period", "text", "", None, "once | month | year | hour.", 'price_period == "month"'),
    ("title", "text", "", None, "Listing title.", 'known(title)'),
    ("source", "text", "", None, "Source platform, e.g. flatfox, tutti, ricardo.", 'source != "tutti"'),
    ("country", "text?", "", None, "ISO country code.", 'country == "CH"'),
    ("postcode", "text?", "", None, "Postcode, if known.", 'postcode in ["8037", "8049"]'),
    ("place", "text?", "", None, "Place name.", 'place == "Zürich"'),
    ("geo_precision", "text?", "", None, "exact | address | postcode | place: how far to trust the pin.",
     'geo_precision in ["exact", "address"]'),
    ("lat", "number?", "", None, "Latitude.", "known(lat)"),
    ("lon", "number?", "", None, "Longitude.", "known(lon)"),
    ("rooms", "number?", "", ("flat",), "Rooms as the listing counts them (3.5); an asked metric of the "
     "same name fills it from the text.", "rooms >= 2"),
    ("living_area_m2", "number? (m²)", "", ("flat",), "Living area; asked from the text when the "
     "source has none.", "price / living_area_m2"),
    ("floor", "number?", "", ("flat",), "Floor, 0 = ground floor.", "coalesce(floor, 1) >= 1"),
    ("is_furnished", "bool?", "", ("flat",), "Furnished, as the source says.", "not is_furnished"),
    ("is_temporary", "bool?", "", ("flat",), "Sublet / fixed-term flag, as the source says "
     "(temporary() also reads the text).", "not is_temporary"),
    ("offer_type", "text?", "", ("flat",), "rent | buy.", 'offer_type == "rent"'),
    ("category", "text?", "", None, "apartment | house | room for homes; the source's category else.",
     'category == "apartment"'),
    ("year_built", "number?", "", ("flat",), "Construction year, where the source gives it.",
     "year_built >= 1990"),
    ("year_renovated", "number?", "", ("flat",), "Last renovation year.", "year_renovated >= 2015"),
    ("rent_net", "number?", "", ("flat",), "Net rent without charges.", "price - rent_net"),
    ("rent_charges", "number?", "", ("flat",), "Monthly charges (Nebenkosten).", "rent_charges <= 250"),
    ("available_from", "text?", "", ("flat",), "Availability as the source states it.", "known(available_from)"),
    ("auction_end_at", "text?", "", ("item",), "When an auction ends; null for fixed price.",
     "known(auction_end_at)"),
    ("has_buy_now", "bool?", "", ("item",), "Whether an auction also offers buy-now.", "has_buy_now"),
    ("shipping_cost", "number?", "", ("item",), "Shipping cost (eBay).", "price + coalesce(shipping_cost, 0)"),
    ("distance_km", "number? (km)", "geocode", None,
     "Straight-line km from the owner's home place to the listing.", "distance_km <= 30"),
    ("is_relevant", "bool?", "ai_extract", None,
     "The model's verdict that the listing is what the hunt is after.", "is_relevant"),
    ("estimated_value", "number? (listing currency)", "ai_judge", ("item", "flat"),
     "The judge's fair value, given without seeing the price.", "estimated_value - price"),
    ("value_factor", "number?", "ai_judge", ("item", "flat"),
     "estimated_value / price (1.5 = worth half again its price).", "value_factor >= 1.3"),
    ("confidence", "number? (0-1)", "ai_judge", None, "The judge's confidence.", "confidence >= 0.5"),
    ("rank", "number? (0-100)", "decide", None,
     "Weighted mean of the hunt's score metrics; what the pass threshold is compared with.", "rank >= 60"),
    ("percentile", "number? (%)", "decide", None, "Where the rank falls among the last 90 days'.",
     "percentile >= 90"),
    ("rarity_days", "number? (days)", "decide", None, "How many days' listings it takes to see one "
     "this good.", "rarity_days >= 7"),
    ("market_median", "number? (per m²)", "comparables", ("flat",),
     "Median price per m² of stored comparable listings nearby.", "price / living_area_m2 / market_median"),
    ("market_percentile", "number? (%)", "comparables", ("flat",),
     "Where this price per m² falls among the comparables.", "market_percentile <= 30"),
    ("expected_price", "number?", "comparables", ("flat",), "Comparables' median applied to this area.",
     "expected_price - price"),
]
VARIABLES = [Entry(n, "variable", n, t, d, e, presets=p or ("item", "flat", "job"), requires=r)
             for n, t, r, p, d, e in _VARIABLES]

# Location report keys, as the components that write them declare them.
# (key, type, component, null cases, doc)
_REPORT = [
    ("precision", "text", "location_report", "never", "Precision of the point the report was built for."),
    ("distance_home_km", "number (km)", "location_report", "owner has no home place",
     "Straight line to the owner's home place."),
    ("oev_class", "text A-D?", "location_report", "outside every class, or not checked",
     "ÖV-Güteklasse; prefer transit_class()."),
    ("oev_checked", "bool", "location_report", "never", "Whether the transit class was looked up at an "
     "address-precise point."),
    ("road_noise_db", "number (dB(A))?", "location_report",
     "location known only to the postcode, outside CH, or below the noise model's floor (quiet)",
     "Road traffic noise by day (BAFU sonBASE)."),
    ("road_noise_night_db", "number (dB(A))?", "location_report", "as road_noise_db", "Road noise at night."),
    ("rail_noise_db", "number (dB(A))?", "location_report", "as road_noise_db", "Rail noise by day."),
    ("building", "object?", "location_report", "not address-precise, or no register entry",
     "Building register: year_built, storeys, dwellings, heating, address."),
    ("building.year_built", "number?", "location_report", "as building", "Construction year (GWR)."),
    ("building.storeys", "number?", "location_report", "as building", "Storeys above ground."),
    ("building.dwellings", "number?", "location_report", "as building", "Dwellings in the building."),
    ("building.heating", "text?", "location_report", "as building", "Heating type."),
    ("building.address", "text?", "location_report", "as building", "Street and number."),
    ("nearest_stops", "list?", "location_report", "stop service unavailable",
     "Up to three stops: {id, name, distance_m}."),
    ("amenities", "object?", "location_report", "OpenStreetMap unavailable",
     "Counts within walking distance."),
    ("amenities.supermarkets_600m", "number?", "location_report", "as amenities", "Shops within 600 m."),
    ("amenities.parks_800m", "number?", "location_report", "as amenities", "Parks and playgrounds within 800 m."),
    ("amenities.schools_800m", "number?", "location_report", "as amenities", "Schools and kindergartens within 800 m."),
    ("amenities.restaurants_500m", "number?", "location_report", "as amenities", "Restaurants, cafés, bars within 500 m."),
    ("missing", "list", "location_report", "never", "What could not be looked up, in words."),
    ("commutes", "list?", "travel", "travel not run yet",
     "One trip per anchor: {label, place_id, anchor, max_minutes, minutes, mode, transfers, "
     "walk_minutes, from_stop, to_stop, straight_km, estimated, ok}; prefer travel_minutes()."),
]
REPORT_KEYS = [Entry(k, "report_key", f'report("{k}")', t, d + f" Null when: {n}.", f'report("{k}")',
                     presets=("flat",) if c == "location_report" else ("flat", "job"), requires=c)
               for k, t, c, n, d in _REPORT]
# What each component may write at the top level of the report.
REPORT_WRITERS = {c: {e.name for e in REPORT_KEYS if e.requires == c and "." not in e.name}
                  for c in ("location_report", "travel")}

BY_NAME = {e.name: e for e in FUNCTIONS + VARIABLES}
FUNCTION_BY_NAME = {e.name: e for e in FUNCTIONS}
REPORT_BY_NAME = {e.name: e for e in REPORT_KEYS}
MODES = ("transit",)


def entries(kind: str | None = None) -> list[Entry]:
    return [e for e in FUNCTIONS + VARIABLES + REPORT_KEYS if kind in (None, e.kind)]


# ─── The metric object and the grammar, for describe_metric_system ─

METRIC_SCHEMA = {
    "name": "snake_case identifier, unique in the hunt, not starting with rating_ or _. It is the "
            "name formulas, where-filters and stats use.",
    "label": "Display name. Default: the name, humanised.",
    "type": "number | bool | choice | text | score. Default number (score when only weight is given).",
    "formula": "An expression (see grammar). Exactly one of formula / ask, except for score.",
    "ask": "A question the model answers per listing (asked metric), or for score the rubric the "
           "judge rates 0-100.",
    "sources": "ask only: who may answer, tried in order: listing (the source's own field of the same "
               "name), alert (a portal alert's guarantee), text (ai_extract), photos (photo_markers). "
               "Default [\"text\"].",
    "choices": "choice only: the allowed answers. Required for an asked choice.",
    "pass": "Optional gate. number/score: {\"min\": x, \"max\": y}; bool: {\"is\": true|false}; "
            "choice/text: {\"in\": [...]}. A listing missing it is rejected (before the model) or "
            "failed (after). The gate runs at the earliest stage its inputs allow (no stage to choose).",
    "if_unknown": "pass (default) | fail: what a gate does when the value is null. fail applies only "
                  "at the last stage that could still fill the value.",
    "weight": "score only: weight in the rank (default 1). Rank = Σ w·score / Σ w over scores given.",
    "pin": "true: shown on the alert card and as a column of the listing row, under the price.",
    "unit": "Shown after the value; \"money\" formats in the listing's currency, \"%\" and \"×\" attach.",
    "decimals": "Digits shown (0-6).",
    "better": "lower | higher: which way is good; colours the value against good/bad.",
    "good": "Value at or beyond which it shows good (with better).",
    "bad": "Value at or beyond which it shows bad (with better).",
    "reason": "bool gates: what a failure says (\"auction only\"); default worded from label/ask.",
}
HUNT_FIELDS = {
    "display": "List of column names a listing row shows (metric names or built-ins such as rank, "
               "*_min); null = pinned metrics then the defaults.",
    "views": "Saved workspace filters: [{name, show, sort, dir, min/max/is filters}].",
    "decide": "{\"min_rank\": n} fixed pass threshold on rank, or {\"target_per_day\": n}: the "
              "threshold calibrated daily to give about n passes a day.",
    "calibration": "Read only. {threshold, target_per_day, ranked, days, at} for a target, and "
                   "\"suggested\": the rank threshold that best separates good from bad labels "
                   "(>= 30 labels; apply it with update_hunt decide.min_rank).",
    "alert_guarantees": "Flat hunts: what the hunt's portal alert emails already guarantee "
                        "(balcony, not_ground_floor); answers an asked metric with source alert.",
    "term_tuning": "Item hunts: term_decay (0-1, default 0.9) and term_min_observations (default 3) "
                   "of the search-term sampler.",
}
GRAMMAR = {
    "values": "numbers, \"text\", true, false, null; lists [a, b] for `in`.",
    "arithmetic": "+ - * / // % ** (powers up to 16). Division by zero gives null.",
    "comparison": "== != < <= > >=, chainable (1 < x < 5); `x in [..]`, `x not in [..]`, "
                  "`\"sub\" in text`. Ordering compares as numbers.",
    "logic": "and, or, not; `a if cond else b`.",
    "names": "a built-in variable, a listing attribute, any metric of the hunt by name (a score by "
             "its name, e.g. overall), a hunt column (e.g. rating_home).",
    "null": "Any arithmetic or comparison with null is null. and/or are three-valued: "
            "false and null = false, true or null = true, otherwise null. not null = null. "
            "coalesce(x, d) and known(x) handle missing values.",
    "if_unknown": "A gate whose formula is null is 'unknown': it passes (if_unknown pass) or, once "
                  "nothing later can fill it, fails (if_unknown fail). A display metric shows —.",
    "limits": "At most 400 characters; no attribute access, indexing, keywords or comprehensions.",
}
EXAMPLES = [
    {"what": "gate on an asked yes/no (balcony)",
     "metric": {"name": "balcony", "type": "bool", "ask": "Does it have a private balcony, terrace or loggia?",
                "sources": ["alert", "text", "photos"], "pass": {"is": True}}},
    {"what": "computed display metric", "metric": {"name": "price_per_m2", "label": "Price per m²",
     "formula": "price / living_area_m2", "unit": "per m²", "decimals": 1, "better": "lower", "pin": True}},
    {"what": "commute minutes to an anchor (place_id 2)", "metric": {"name": "commute_eth", "label": "ETH",
     "type": "number", "formula": "travel_minutes(2)", "pin": True, "unit": "min", "decimals": 0,
     "better": "lower"}},
]

# Other attributes some sources set, readable by name but not documented one
# by one: they are null for every other source.
ATTRIBUTES = ("features", "seller", "bids", "best_offer", "commercial", "condition", "listed_at",
              "object_type", "bathrooms", "canton", "negotiable", "shipping", "top_ad", "buy_now",
              "street", "via", "agency", "price_m2_yearly", "seller_feedback", "guaranteed",
              "from_email", "thumbnail", "image_hash", "priority_until")
