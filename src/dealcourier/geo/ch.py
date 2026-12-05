"""The Swiss provider: federal and open-data services for points in CH and LI.

* geocoding, transit quality class and the building register come from the
  federal geoportal API (api3.geo.admin.ch),
* road and rail noise from its WMS (the noise layers are rasters, so they are
  not available through `identify`, only through GetFeatureInfo),
* stops and public-transport commutes from transport.opendata.ch,
* map overlays (noise, transit class) from the federal WMS; base maps are
  the global provider's (OpenStreetMap, Esri aerial).

Postcodes come from the global provider's GeoNames tables. Liechtenstein
shares the Swiss postal system and turns up on Swiss portals, so this provider
covers both and a "CH" listing's code is looked up in both tables.
"""

import re
from datetime import datetime, timedelta

from dealcourier.geo.base import (MIN_INTERVAL, WALK_M_PER_MIN, GeoProvider, cached, json_of,
                                  point_key, request)

GEOADMIN = "https://api3.geo.admin.ch/rest/services/api"
WMS = "https://wms.geo.admin.ch/"
TRANSPORT = "https://transport.opendata.ch/v1"
MIN_INTERVAL.update({"transport.opendata.ch": 0.4})

_TAG = re.compile(r"<[^>]+>")
# geo.admin's result origins -> listing precision.
PRECISION = {"address": "address", "zipcode": "postcode"}


# ─── Geocoding ──────────────────────────────────────────────────

def _search(text: str, limit: int) -> list[dict] | None:
    data = json_of(request("GET", f"{GEOADMIN}/SearchServer", "api3.geo.admin.ch", params={
        "searchText": text, "type": "locations", "sr": "4326", "limit": limit,
    }))
    if data is None:
        return None
    out = []
    for item in data.get("results") or []:
        attrs = item.get("attrs") or {}
        if attrs.get("lat") is not None:
            out.append({"lat": attrs["lat"], "lon": attrs["lon"],
                        "label": _TAG.sub("", attrs.get("label") or ""),
                        # address | zipcode | gg25 (municipality) | gazetteer | ...
                        "origin": attrs.get("origin")})
    return out


def geocode(text: str) -> dict | None:
    """Address or place -> {lat, lon, label, origin} via the federal search."""
    text = (text or "").strip()
    if len(text) < 3:
        return None

    def fetch():
        hits = _search(text, 1)
        return hits is not None, (hits[0] if hits else None)

    return cached("geocode", f"geocode:{text.lower()}", fetch)


# ─── Federal layers ─────────────────────────────────────────────

def _identify(layer: str, lat: float, lon: float, tolerance: int = 0) -> tuple[bool, list]:
    d = 0.003
    data = json_of(request("GET", f"{GEOADMIN}/MapServer/identify", "api3.geo.admin.ch", params={
        "geometry": f"{lon},{lat}", "geometryType": "esriGeometryPoint", "sr": "4326",
        "layers": f"all:{layer}", "tolerance": tolerance,
        "mapExtent": f"{lon - d},{lat - d},{lon + d},{lat + d}",
        "imageDisplay": "600,600,96", "returnGeometry": "false", "lang": "de",
    }))
    return (False, []) if data is None else (True, data.get("results") or [])


def oev_class(lat: float, lon: float) -> dict:
    """ÖV-Güteklasse A (best) .. D at the point. {"checked": bool, "class": str|None}.

    "checked" separates "outside every class" (a real, bad answer) from "the
    lookup failed" (no answer), which the location limits treat differently.
    """
    def fetch():
        ok, results = _identify("ch.are.gueteklassen_oev", lat, lon)
        if not ok:
            return False, None
        if not results:
            return True, {"class": None}
        label = (results[0].get("attributes") or {}).get("klasse_de") or ""
        match = re.match(r"\s*([A-D])\b", label)
        return True, {"class": match.group(1) if match else None, "label": label}

    value = cached("oev", point_key("oev", lat, lon, 4), fetch)
    if value is None:
        return {"checked": False, "class": None}
    return {"checked": True, **value}


def noise_db(lat: float, lon: float, layer: str) -> float | None:
    """Modelled noise in dB(A) from a BAFU raster, via WMS GetFeatureInfo."""
    def fetch():
        d = 0.0005
        r = request("GET", WMS, "wms.geo.admin.ch", params={
            "SERVICE": "WMS", "VERSION": "1.3.0", "REQUEST": "GetFeatureInfo",
            "LAYERS": layer, "QUERY_LAYERS": layer, "CRS": "EPSG:4326",
            "BBOX": f"{lat - d},{lon - d},{lat + d},{lon + d}",
            "WIDTH": "101", "HEIGHT": "101", "I": "50", "J": "50",
            "INFO_FORMAT": "text/plain", "FEATURE_COUNT": "1",
        })
        if r is None:
            return False, None
        match = re.search(r"value_0\.name\s*=\s*'([\d.]+)'", r.text)
        # No feature means below the model's floor: a quiet spot, not an error.
        return True, (float(match.group(1)) if match else None)

    return cached("noise", point_key(f"noise:{layer}", lat, lon, 4), fetch)


# GWR codes -> words. Only the common ones; anything else is reported raw.
HEATING_SOURCE = {
    7500: "none", 7501: "air", 7510: "geothermal", 7511: "geothermal probe",
    7512: "geothermal collector", 7513: "water", 7520: "gas", 7530: "oil",
    7540: "wood", 7541: "wood", 7542: "wood chips", 7543: "pellets",
    7550: "waste heat", 7560: "electric", 7570: "solar", 7580: "district heating",
    7581: "district heating", 7582: "district heating", 7598: "unknown", 7599: "other",
}
HEATING_SYSTEM = {
    7410: "heat pump", 7411: "heat pump", 7420: "solar thermal", 7430: "boiler",
    7431: "boiler", 7432: "condensing boiler", 7433: "boiler", 7434: "condensing boiler",
    7435: "stove", 7436: "stove", 7440: "CHP", 7441: "CHP", 7450: "electric",
    7451: "electric", 7452: "electric", 7460: "district heating", 7461: "district heating",
    7499: "other",
}


def building(lat: float, lon: float) -> dict | None:
    """Federal building & dwelling register (GWR) entry nearest the point."""
    def fetch():
        ok, results = _identify("ch.bfs.gebaeude_wohnungs_register", lat, lon, tolerance=10)
        if not ok:
            return False, None
        if not results:
            return True, None
        a = results[0].get("attributes") or {}
        system = HEATING_SYSTEM.get(a.get("gwaerzh1"))
        source = HEATING_SOURCE.get(a.get("genh1"))
        parts = [x for x in (system, source) if x and x not in ("unknown", "other")]
        # "district heating / district heating" says nothing twice.
        heating = " / ".join(dict.fromkeys(parts)) or None
        return True, {
            "year_built": a.get("gbauj"),
            "storeys": a.get("gastw"),
            "dwellings": a.get("ganzwhg"),
            "footprint_m2": a.get("garea"),
            "heating": heating,
            "address": a.get("strname_deinr"),
        }

    # ~10 m: a building, not a block.
    return cached("gwr", point_key("gwr", lat, lon, 4), fetch)


# ─── Transit ────────────────────────────────────────────────────

def nearest_stops(lat: float, lon: float, limit: int = 3) -> list[dict] | None:
    def fetch():
        data = json_of(request("GET", f"{TRANSPORT}/locations", "transport.opendata.ch",
                               params={"x": lat, "y": lon, "type": "station"}))
        if data is None:
            return False, None
        # The first hit is often the queried address itself, without an id.
        stops = [{"id": s["id"], "name": s.get("name"), "distance_m": round(s.get("distance") or 0)}
                 for s in data.get("stations") or [] if s.get("id")]
        return True, stops[:5]

    stops = cached("stops", point_key("stops", lat, lon, 3), fetch)
    return stops[:limit] if stops is not None else None


def _next_weekday_morning() -> tuple[str, str]:
    """Next Tuesday-to-Thursday, so holidays-adjacent Mondays and Fridays don't
    skew the timetable. Departure 07:45: a commute, not a leisure trip."""
    day = datetime.now() + timedelta(days=1)
    while day.weekday() not in (1, 2, 3):
        day += timedelta(days=1)
    return day.strftime("%Y-%m-%d"), "07:45"


def _minutes(duration: str | None) -> float | None:
    # "00d00:21:00"
    match = re.match(r"(\d+)d(\d+):(\d+):(\d+)", duration or "")
    if not match:
        return None
    d, h, m, s = map(int, match.groups())
    return d * 1440 + h * 60 + m + s / 60


def route(from_id: str, to_id: str) -> dict | None:
    """Fastest morning connection between two stop ids. Cached per stop pair,
    which is what makes this affordable: every flat near the same stop shares
    one answer."""
    if from_id == to_id:
        return {"minutes": 0, "transfers": 0}

    def fetch():
        date, at = _next_weekday_morning()
        data = json_of(request("GET", f"{TRANSPORT}/connections", "transport.opendata.ch", params={
            "from": from_id, "to": to_id, "date": date, "time": at, "limit": 4,
        }, timeout=30))
        if data is None:
            return False, None
        best = None
        for c in data.get("connections") or []:
            minutes = _minutes(c.get("duration"))
            if minutes is not None and (best is None or minutes < best["minutes"]):
                best = {"minutes": round(minutes), "transfers": c.get("transfers")}
        return True, best

    return cached("route", f"route:{from_id}:{to_id}", fetch)


def transit(a: tuple, b: tuple) -> dict | None:
    """Door to door by timetable: walk to the nearest stop, ride, walk from the
    destination's nearest stop. None when either stop or the route is unknown."""
    origin, target = nearest_stops(*a, 1), nearest_stops(*b, 1)
    if not (origin and target):
        return None
    leg = route(origin[0]["id"], target[0]["id"])
    if leg is None:
        return None
    walk = (origin[0]["distance_m"] + target[0]["distance_m"]) / WALK_M_PER_MIN
    return {"minutes": round(leg["minutes"] + walk), "transfers": leg.get("transfers"),
            "walk_minutes": round(walk), "from_stop": origin[0]["name"],
            "to_stop": target[0]["name"], "mode": "transit"}


def _wms(layer: str, name: str, attribution: str) -> dict:
    return {"id": layer, "name": name, "type": "overlay", "url": WMS, "wms_layers": layer,
            "opacity": 0.55, "max_zoom": 19, "attribution": attribution}


class Swiss(GeoProvider):
    countries = {"CH", "LI"}

    def geocode(self, text, country):
        hit = geocode(text)
        if hit is None:
            return None
        return {"lat": hit["lat"], "lon": hit["lon"], "label": hit["label"], "country": "CH",
                "precision": PRECISION.get(hit.get("origin"), "place")}

    def search(self, text, country, limit):
        hits = _search(text, limit) or []
        return [{"lat": h["lat"], "lon": h["lon"], "label": h["label"], "country": "CH",
                 "precision": PRECISION.get(h["origin"], "place")} for h in hits]

    def travel(self, a, b, mode):
        return transit(a, b) if mode == "transit" else None

    def context(self, lat, lon, precision):
        out: dict = {}
        missing: list[str] = []
        # Point lookups only mean something at a known address. A postcode
        # centroid sits in an arbitrary street; its noise level would be fiction.
        pointwise = precision in ("exact", "address")

        oev = oev_class(lat, lon)
        out["oev_class"] = oev.get("class")
        out["oev_checked"] = oev.get("checked", False) and pointwise
        if not oev.get("checked"):
            missing.append("transit class")

        if pointwise:
            out.update(road_noise_db=noise_db(lat, lon, "ch.bafu.laerm-strassenlaerm_tag"),
                       road_noise_night_db=noise_db(lat, lon, "ch.bafu.laerm-strassenlaerm_nacht"),
                       rail_noise_db=noise_db(lat, lon, "ch.bafu.laerm-bahnlaerm_tag"))
            register = building(lat, lon)
            if register:
                out["building"] = register
            else:
                missing.append("building register")
        else:
            missing.append("noise and building (location only known to the postcode)")

        stops = nearest_stops(lat, lon, 3)
        if stops is not None:
            out["nearest_stops"] = stops
        else:
            missing.append("nearest stops")
        out["missing"] = missing
        return out

    def map_layers(self):
        return [
            _wms("ch.bafu.laerm-strassenlaerm_tag", "Road noise (day)", "&copy; BAFU"),
            _wms("ch.bafu.laerm-strassenlaerm_nacht", "Road noise (night)", "&copy; BAFU"),
            _wms("ch.bafu.laerm-bahnlaerm_tag", "Rail noise (day)", "&copy; BAFU"),
            _wms("ch.are.gueteklassen_oev", "Public transport class", "&copy; ARE"),
        ]
