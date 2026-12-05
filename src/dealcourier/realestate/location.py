"""The location report: what living at this point is like.

Assembled through the geo layer, so the fields depend on what the point's
country provider can answer (noise and transit class only exist where some
provider fills them). Each field is independent, so one service being down
leaves a gap rather than an empty report, and the gaps are listed so the
evaluator (and you) can tell "quiet street" from "unknown".
"""

import logging

from dealcourier import geo
from dealcourier.pipeline.registry import REPORT_WRITERS

logger = logging.getLogger("dealcourier.realestate.location")

# WHO guideline for road traffic noise (Lden), used as the reference line in
# the UI and in the prompt. Swiss limits for residential zones are 60 day /
# 50 night dB(A); above those the BAFU raster is already flagging a problem.
WHO_ROAD_DB = 53
SWISS_LIMIT_DAY_DB = 60
REPORT_KEYS = REPORT_WRITERS["location_report"]


def build_report(lat: float, lon: float, precision: str | None,
                 home: tuple[float, float] | None = None, country: str | None = None) -> dict:
    report: dict = {"precision": precision}
    if home:
        report["distance_home_km"] = round(geo.haversine_km(home[0], home[1], lat, lon), 1)
    report.update(geo.context(lat, lon, precision, country))
    unregistered = set(report) - REPORT_KEYS
    if unregistered:   # pipeline/registry declares every key formulas may read
        logger.warning(f"Location report wrote unregistered key(s): {', '.join(sorted(unregistered))}")
    return report


def commutes(lat: float, lon: float, anchors, country: str | None = None) -> list[dict]:
    """Transit trips to the hunt's places (pipeline/config.Anchor)."""
    trips = []
    for anchor in anchors:
        try:
            trip = geo.travel((lat, lon), (anchor.lat, anchor.lon), "transit", country)
        except Exception as e:  # one anchor failing must not sink the rest
            logger.warning(f"Commute to {anchor.label} failed: {e}")
            continue
        c = {"label": anchor.label, "max_minutes": anchor.max_minutes,
             "anchor": [anchor.lat, anchor.lon], **trip}
        if getattr(anchor, "place_id", None) is not None:   # what travel_minutes(id) matches on
            c["place_id"] = anchor.place_id
        if c["max_minutes"] is not None and c.get("minutes") is not None:
            c["ok"] = c["minutes"] <= c["max_minutes"]
        trips.append(c)
    return trips


def report_text(report: dict | None) -> str:
    """The location report as compact lines for the prompt."""
    if not report:
        return "No location data."
    lines = []
    precision = report.get("precision") or "unknown"
    lines.append(f"Location precision: {precision}")
    if report.get("oev_class") or report.get("oev_checked"):
        lines.append(f"Public transport quality class (ÖV-Güteklasse; A/B excellent, D or none "
                     f"means car-dependent): {report.get('oev_class') or 'none (poorly served)'}")
    if report.get("road_noise_db") is not None:
        lines.append(
            f"Road noise: {report['road_noise_db']:.0f} dB(A) day"
            + (f", {report['road_noise_night_db']:.0f} night"
               if report.get("road_noise_night_db") is not None else "")
            + f" (WHO guideline {WHO_ROAD_DB}, Swiss residential limit {SWISS_LIMIT_DAY_DB} day; "
              f"above {SWISS_LIMIT_DAY_DB} by day is a real drawback, above {SWISS_LIMIT_DAY_DB + 5} serious)")
    elif report.get("precision") in ("exact", "address"):
        lines.append("Road noise: below the model's floor (quiet)")
    if report.get("rail_noise_db") is not None:
        lines.append(f"Rail noise: {report['rail_noise_db']:.0f} dB(A) day")
    b = report.get("building") or {}
    if b:
        bits = [f"built {b['year_built']}" if b.get("year_built") else None,
                f"{b['storeys']} storeys" if b.get("storeys") else None,
                f"{b['dwellings']} dwellings" if b.get("dwellings") else None,
                f"heating {b['heating']}" if b.get("heating") else None]
        lines.append("Building register: " + ", ".join(x for x in bits if x))
    stops = report.get("nearest_stops") or []
    if stops:
        lines.append("Nearest stops: " + ", ".join(
            f"{s['name']} {s['distance_m']} m" for s in stops))
    for c in report.get("commutes") or []:
        if c.get("minutes") is None:
            continue
        detail = f"{c['minutes']} min"
        if c.get("mode") == "walk":
            detail += " on foot"
        elif c.get("transfers") is not None:
            detail += f", {c['transfers']} transfer(s)"
        if c.get("estimated"):
            detail += " (estimated, routing unavailable)"
        if c.get("max_minutes") is not None:
            detail += f", user's limit {c['max_minutes']:.0f}"
        lines.append(f"Commute to {c['label']}: {detail}")
    amen = report.get("amenities")
    if amen:
        lines.append(
            f"Within walking distance: {amen.get('supermarkets_600m', 0)} shops (600 m), "
            f"{amen.get('parks_800m', 0)} parks/playgrounds (800 m), "
            f"{amen.get('schools_800m', 0)} schools/kindergartens (800 m), "
            f"{amen.get('restaurants_500m', 0)} restaurants/cafés (500 m)")
    if report.get("distance_home_km") is not None:
        lines.append(f"Distance from the user's home postcode: {report['distance_home_km']} km")
    if report.get("missing"):
        lines.append("Unavailable: " + "; ".join(report["missing"]))
    return "\n".join(lines)
