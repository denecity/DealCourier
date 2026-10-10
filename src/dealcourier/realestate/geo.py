"""Free location services, cached and throttled.

Everything here answers a question about a point in Switzerland:

* geocoding, transit quality class and the building register come from the
  federal geoportal API (api3.geo.admin.ch),
* road and rail noise from its WMS (the noise layers are rasters, so they are
  not available through `identify`, only through GetFeatureInfo),
* stops and commutes from transport.opendata.ch,
* amenities from OpenStreetMap's Overpass API, which is often overloaded and
  is therefore strictly best-effort.

Every function returns None when it cannot answer, never raises, and never
guesses. Answers are cached in the `geo_cache` table keyed by service and a
rounded coordinate, so neighbouring flats and re-evaluations cost nothing.
Requests to one host are spaced out across all evaluation threads.
"""

import logging
import re
import threading
import time
from datetime import datetime, timedelta

import httpx

from dealcourier.db.engine import get_session
from dealcourier.db.models import GeoCache
from dealcourier.timeutil import utc_now

logger = logging.getLogger("dealcourier.realestate.geo")

UA = {"User-Agent": "DealCourier/1.2 (personal flat search; github.com/denecity/DealCourier)"}
GEOADMIN = "https://api3.geo.admin.ch/rest/services/api"
WMS = "https://wms.geo.admin.ch/"
TRANSPORT = "https://transport.opendata.ch/v1"

# How long an answer stays good. Noise models and the building register change
# on a scale of years; timetables change every December.
TTL_DAYS = {"geocode": 365, "oev": 180, "noise": 365, "gwr": 365,
            "stops": 90, "route": 30, "amenities": 90}

# Seconds between requests to one host, shared by all threads.
MIN_INTERVAL = {"api3.geo.admin.ch": 0.2, "wms.geo.admin.ch": 0.2,
                "transport.opendata.ch": 0.4, "overpass": 2.0}

_host_locks: dict[str, threading.Lock] = {}
_host_last: dict[str, float] = {}
_registry_lock = threading.Lock()

# Overpass failing is the normal case at peak hours. After a failure it is left
# alone for a while rather than hammered once per listing.
_overpass_backoff_until = 0.0


def _throttle(host: str) -> None:
    with _registry_lock:
        lock = _host_locks.setdefault(host, threading.Lock())
    with lock:
        wait = MIN_INTERVAL.get(host, 0.2) - (time.monotonic() - _host_last.get(host, 0.0))
        if wait > 0:
            time.sleep(wait)
        _host_last[host] = time.monotonic()


def _request(method: str, url: str, host: str, timeout: float = 20, **kwargs) -> httpx.Response | None:
    _throttle(host)
    try:
        response = httpx.request(method, url, headers=UA, timeout=timeout, **kwargs)
        response.raise_for_status()
        return response
    except httpx.HTTPError as e:
        logger.debug(f"{host} request failed: {e}")
        return None


# ─── Cache ──────────────────────────────────────────────────────

_MISS = object()


def point_key(service: str, lat: float, lon: float, decimals: int = 4) -> str:
    """4 decimals is ~10 m north-south; 3 is ~100 m."""
    return f"{service}:{round(lat, decimals)}:{round(lon, decimals)}"


def cache_get(key: str, service: str):
    session = get_session()
    try:
        row = session.get(GeoCache, key)
        if row is None:
            return _MISS
        if row.fetched_at < utc_now() - timedelta(days=TTL_DAYS.get(service, 90)):
            return _MISS
        return row.value
    except Exception as e:
        logger.debug(f"geo cache read failed: {e}")
        return _MISS
    finally:
        session.close()


def cache_put(key: str, value) -> None:
    session = get_session()
    try:
        row = session.get(GeoCache, key)
        if row is None:
            session.add(GeoCache(key=key, value=value, fetched_at=utc_now()))
        else:
            row.value = value
            row.fetched_at = utc_now()
        session.commit()
    except Exception as e:
        session.rollback()
        logger.debug(f"geo cache write failed: {e}")
    finally:
        session.close()


def cached(service: str, key: str, fetch, store_none: bool = True):
    """Return the cached answer or fetch, store and return it.

    `fetch` returns (ok, value). A failed request (ok False) is not cached, so
    a transient outage does not get remembered as "no data here" for a year.
    """
    hit = cache_get(key, service)
    if hit is not _MISS:
        return hit
    ok, value = fetch()
    if ok and (value is not None or store_none):
        cache_put(key, value)
    return value


# ─── Geocoding ──────────────────────────────────────────────────

_TAG = re.compile(r"<[^>]+>")


def geocode(text: str) -> dict | None:
    """Address or place -> {lat, lon, label, origin} via the federal search."""
    text = (text or "").strip()
    if len(text) < 3:
        return None

    def fetch():
        r = _request("GET", f"{GEOADMIN}/SearchServer", "api3.geo.admin.ch", params={
            "searchText": text, "type": "locations", "sr": "4326", "limit": 1,
        })
        if r is None:
            return False, None
        try:
            results = r.json().get("results") or []
        except ValueError:
            return False, None
        if not results:
            return True, None
        attrs = results[0].get("attrs") or {}
        if attrs.get("lat") is None:
            return True, None
        return True, {
            "lat": attrs["lat"], "lon": attrs["lon"],
            "label": _TAG.sub("", attrs.get("label") or ""),
            # address | zipcode | gg25 (municipality) | gazetteer | ...
            "origin": attrs.get("origin"),
            "feature_id": attrs.get("featureId"),
        }

    return cached("geocode", f"geocode:{text.lower()}", fetch)


def search_places(text: str, limit: int = 6) -> list[dict]:
    """Autocomplete for the hunt editor. Not cached: it is interactive."""
    text = (text or "").strip()
    if len(text) < 2:
        return []
    r = _request("GET", f"{GEOADMIN}/SearchServer", "api3.geo.admin.ch", params={
        "searchText": text, "type": "locations", "sr": "4326", "limit": limit,
    })
    if r is None:
        return []
    try:
        results = r.json().get("results") or []
    except ValueError:
        return []
    out = []
    for item in results:
        attrs = item.get("attrs") or {}
        if attrs.get("lat") is None:
            continue
        out.append({
            "label": _TAG.sub("", attrs.get("label") or ""),
            "lat": attrs["lat"], "lon": attrs["lon"],
            "origin": attrs.get("origin"),
        })
    return out


# ─── Federal layers ─────────────────────────────────────────────

def _identify(layer: str, lat: float, lon: float, tolerance: int = 0) -> tuple[bool, list]:
    d = 0.003
    r = _request("GET", f"{GEOADMIN}/MapServer/identify", "api3.geo.admin.ch", params={
        "geometry": f"{lon},{lat}", "geometryType": "esriGeometryPoint", "sr": "4326",
        "layers": f"all:{layer}", "tolerance": tolerance,
        "mapExtent": f"{lon - d},{lat - d},{lon + d},{lat + d}",
        "imageDisplay": "600,600,96", "returnGeometry": "false", "lang": "de",
    })
    if r is None:
        return False, []
    try:
        return True, r.json().get("results") or []
    except ValueError:
        return False, []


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
        r = _request("GET", WMS, "wms.geo.admin.ch", params={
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
        r = _request("GET", f"{TRANSPORT}/locations", "transport.opendata.ch",
                     params={"x": lat, "y": lon, "type": "station"})
        if r is None:
            return False, None
        try:
            stations = r.json().get("stations") or []
        except ValueError:
            return False, None
        # The first hit is often the queried address itself, without an id.
        stops = [
            {"id": s["id"], "name": s.get("name"), "distance_m": round(s.get("distance") or 0)}
            for s in stations if s.get("id")
        ]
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
        r = _request("GET", f"{TRANSPORT}/connections", "transport.opendata.ch", params={
            "from": from_id, "to": to_id, "date": date, "time": at, "limit": 4,
        }, timeout=30)
        if r is None:
            return False, None
        try:
            connections = r.json().get("connections") or []
        except ValueError:
            return False, None
        best = None
        for c in connections:
            minutes = _minutes(c.get("duration"))
            if minutes is None:
                continue
            if best is None or minutes < best["minutes"]:
                best = {"minutes": round(minutes), "transfers": c.get("transfers")}
        return True, best

    return cached("route", f"route:{from_id}:{to_id}", fetch)


WALK_M_PER_MIN = 80


def commute(lat: float, lon: float, anchor) -> dict:
    """Door-to-door morning commute to an anchor by public transport.

    Walk to the nearest stop, ride, walk from the anchor's nearest stop. Falls
    back to a crow-flies estimate, flagged as such, when routing fails --
    better a labelled guess than a gap in the one number people look at first.
    """
    from dealcourier.distance import haversine_km

    out = {"label": anchor.label, "max_minutes": anchor.max_minutes,
           "anchor": [anchor.lat, anchor.lon]}
    straight = haversine_km(lat, lon, anchor.lat, anchor.lon)
    out["straight_km"] = round(straight, 2)

    if straight < 0.9:
        out.update(minutes=round(straight * 1000 * 1.3 / WALK_M_PER_MIN), mode="walk")
        return out

    origin = nearest_stops(lat, lon, 1)
    target = nearest_stops(anchor.lat, anchor.lon, 1)
    if origin and target:
        leg = route(origin[0]["id"], target[0]["id"])
        if leg is not None:
            walk = (origin[0]["distance_m"] + target[0]["distance_m"]) / WALK_M_PER_MIN
            out.update(
                minutes=round(leg["minutes"] + walk),
                transfers=leg.get("transfers"),
                walk_minutes=round(walk),
                from_stop=origin[0]["name"], to_stop=target[0]["name"],
                mode="transit",
            )
            return out

    out.update(minutes=round(straight * 3.2 + 8), mode="transit", estimated=True)
    return out


# ─── Amenities (OpenStreetMap) ──────────────────────────────────

AMENITY_QUERIES = {
    "supermarkets_600m": ('nwr["shop"~"^(supermarket|convenience)$"]', 600),
    "parks_800m": ('nwr["leisure"~"^(park|playground)$"]', 800),
    "schools_800m": ('nwr["amenity"~"^(school|kindergarten)$"]', 800),
    "restaurants_500m": ('nwr["amenity"~"^(restaurant|cafe|bar)$"]', 500),
}


def amenities(lat: float, lon: float, overpass_url: str) -> dict | None:
    global _overpass_backoff_until

    def fetch():
        global _overpass_backoff_until
        if time.monotonic() < _overpass_backoff_until:
            return False, None
        parts = "".join(
            f'{selector}(around:{radius},{lat},{lon});out count;'
            for selector, radius in AMENITY_QUERIES.values()
        )
        query = f"[out:json][timeout:20];{parts}"
        r = _request("POST", overpass_url, "overpass", timeout=30, data={"data": query})
        if r is None:
            _overpass_backoff_until = time.monotonic() + 600
            return False, None
        try:
            elements = r.json().get("elements") or []
        except ValueError:
            return False, None
        counts = [int((e.get("tags") or {}).get("total", 0))
                  for e in elements if e.get("type") == "count"]
        if len(counts) != len(AMENITY_QUERIES):
            return False, None
        return True, dict(zip(AMENITY_QUERIES, counts))

    # ~100 m: amenity counts over 500-800 m barely move inside a block.
    return cached("amenities", point_key("amenities", lat, lon, 3), fetch, store_none=False)
