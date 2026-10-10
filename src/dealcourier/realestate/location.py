"""The location report: what living at this point is like.

Assembled from the services in `geo.py`. Each field is independent, so one
service being down leaves a gap rather than an empty report, and the gaps are
listed so the evaluator (and you) can tell "quiet street" from "unknown".
"""

import logging

from dealcourier.config import get_config
from dealcourier.distance import get_origin, haversine_km
from dealcourier.realestate import geo
from dealcourier.realestate.criteria import Criteria

logger = logging.getLogger("dealcourier.realestate.location")

# WHO guideline for road traffic noise (Lden), used as the reference line in
# the UI and in the prompt. Swiss limits for residential zones are 60 day /
# 50 night dB(A); above those the BAFU raster is already flagging a problem.
WHO_ROAD_DB = 53
SWISS_LIMIT_DAY_DB = 60


def build_report(lat: float, lon: float, precision: str | None, criteria: Criteria) -> dict:
    cfg = get_config()
    report: dict = {"precision": precision}
    missing: list[str] = []

    home = get_origin()
    report["distance_home_km"] = round(haversine_km(home[0], home[1], lat, lon), 1)

    # Point lookups only mean something at a known address. A postcode
    # centroid sits in an arbitrary street; its noise level would be fiction.
    pointwise = precision in ("exact", "address")

    oev = geo.oev_class(lat, lon)
    report["oev_class"] = oev.get("class")
    report["oev_checked"] = oev.get("checked", False) and pointwise
    if not oev.get("checked"):
        missing.append("transit class")

    if pointwise:
        road = geo.noise_db(lat, lon, "ch.bafu.laerm-strassenlaerm_tag")
        night = geo.noise_db(lat, lon, "ch.bafu.laerm-strassenlaerm_nacht")
        rail = geo.noise_db(lat, lon, "ch.bafu.laerm-bahnlaerm_tag")
        report.update(road_noise_db=road, road_noise_night_db=night, rail_noise_db=rail)
        building = geo.building(lat, lon)
        if building:
            report["building"] = building
        else:
            missing.append("building register")
    else:
        missing.append("noise and building (location only known to the postcode)")

    stops = geo.nearest_stops(lat, lon, 3)
    if stops is not None:
        report["nearest_stops"] = stops
    else:
        missing.append("nearest stops")

    commutes = []
    for anchor in criteria.anchors:
        try:
            commutes.append(geo.commute(lat, lon, anchor))
        except Exception as e:  # one anchor failing must not sink the rest
            logger.warning(f"Commute to {anchor.label} failed: {e}")
    for c in commutes:
        if c.get("max_minutes") is not None and c.get("minutes") is not None:
            c["ok"] = c["minutes"] <= c["max_minutes"]
    report["commutes"] = commutes

    amen = geo.amenities(lat, lon, cfg.overpass_url)
    if amen is not None:
        report["amenities"] = amen
    else:
        missing.append("amenities (OpenStreetMap unavailable)")

    report["missing"] = missing
    return report


def report_text(report: dict | None) -> str:
    """The location report as compact lines for the prompt."""
    if not report:
        return "No location data."
    lines = []
    precision = report.get("precision") or "unknown"
    lines.append(f"Location precision: {precision}")
    if report.get("oev_class") or report.get("oev_checked"):
        lines.append(f"Public transport quality class (ÖV-Güteklasse, A best .. D): "
                     f"{report.get('oev_class') or 'none (poorly served)'}")
    if report.get("road_noise_db") is not None:
        lines.append(
            f"Road noise: {report['road_noise_db']:.0f} dB(A) day"
            + (f", {report['road_noise_night_db']:.0f} night"
               if report.get("road_noise_night_db") is not None else "")
            + f" (WHO guideline {WHO_ROAD_DB}, Swiss residential limit {SWISS_LIMIT_DAY_DB} day)")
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
