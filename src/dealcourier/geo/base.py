"""What every geo provider shares: the interface, the cache and the throttle.

Every lookup returns None when it cannot answer, never raises, and never
guesses. Answers are cached in the `geo_cache` table keyed by service and a
rounded coordinate, so neighbouring listings and re-evaluations cost nothing.
Requests to one host are spaced out across all threads.
"""

import logging
import math
import threading
import time
from datetime import timedelta

import httpx

from dealcourier.db.engine import get_session
from dealcourier.db.models import GeoCache
from dealcourier.timeutil import utc_now

logger = logging.getLogger("dealcourier.geo")

UA = {"User-Agent": "DealCourier/1.2 (personal listing search; github.com/denecity/DealCourier)"}
MODES = ("transit", "car", "bike", "walk")
WALK_M_PER_MIN = 80

# How long an answer stays good. Noise models and building registers change
# on a scale of years; timetables change every December.
TTL_DAYS = {"geocode": 365, "oev": 180, "noise": 365, "gwr": 365,
            "stops": 90, "route": 30, "amenities": 90, "osrm": 90}


class GeoProvider:
    """One per country, plus the global one (countries {"*"}).

    A method answering None means "ask the next provider": the registry falls
    back to the global provider for anything a country provider leaves open.
    Points are (lat, lon) tuples.
    """

    countries: set[str] = set()

    def geocode(self, text: str, country: str | None) -> dict | None:
        """-> {lat, lon, label, precision (address|postcode|place), country}"""
        return None

    def search(self, text: str, country: str | None, limit: int) -> list[dict] | None:
        """Autocomplete for editors: [{label, lat, lon, precision}]."""
        return None

    def travel(self, a: tuple, b: tuple, mode: str) -> dict | None:
        """-> {minutes, mode, ...details}; `estimated: True` when not routed."""
        return None

    def context(self, lat: float, lon: float, precision: str | None) -> dict:
        """What living at the point is like; unanswerable parts go in `missing`."""
        return {}

    def map_layers(self) -> list[dict]:
        """Leaflet-ready layer specs: {id, name, type (base|overlay), url,
        attribution, max_zoom, [wms_layers, opacity, max_native_zoom]}."""
        return []


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in km between two lat/lon points."""
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2
         + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2)
    return 6371.0 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


# ─── Requests ───────────────────────────────────────────────────

# Seconds between requests to one host, shared by all threads. Hosts not
# listed get 0.2 s; the OSM community services ask for at most one a second.
MIN_INTERVAL: dict[str, float] = {}

_host_locks: dict[str, threading.Lock] = {}
_host_last: dict[str, float] = {}
_registry_lock = threading.Lock()


def _throttle(host: str) -> None:
    with _registry_lock:
        lock = _host_locks.setdefault(host, threading.Lock())
    with lock:
        wait = MIN_INTERVAL.get(host, 0.2) - (time.monotonic() - _host_last.get(host, 0.0))
        if wait > 0:
            time.sleep(wait)
        _host_last[host] = time.monotonic()


def request(method: str, url: str, host: str, timeout: float = 20, **kwargs) -> httpx.Response | None:
    _throttle(host)
    try:
        response = httpx.request(method, url, headers=UA, timeout=timeout, **kwargs)
        response.raise_for_status()
        return response
    except httpx.HTTPError as e:
        logger.debug(f"{host} request failed: {e}")
        return None


def json_of(response: httpx.Response | None):
    """The parsed body, or None for a failed request or a non-JSON answer."""
    if response is None:
        return None
    try:
        return response.json()
    except ValueError:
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
        if row is None or row.fetched_at < utc_now() - timedelta(days=TTL_DAYS.get(service, 90)):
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
