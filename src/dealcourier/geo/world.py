"""The global provider: answers for any country, from open OSM-based services.

* postcodes from GeoNames, one CSV per country. Switzerland and Liechtenstein
  are bundled (scrapes stay offline); any other country is downloaded once,
  the first time a listing or place there asks, into the data directory.
  GeoNames: https://download.geonames.org/export/zip/, licence CC BY 4.0.
* geocoding and autocomplete from Photon (OSM data, built for search-as-you-
  type, unlike Nominatim whose policy forbids it),
* car, bike and walking times from the FOSSGIS OSRM routers,
* amenity counts from OpenStreetMap's Overpass API, which is often overloaded
  and is therefore strictly best-effort.

Where routing is unavailable (and for public transport, which has no free
worldwide router) travel falls back to a distance-based estimate, labelled
`estimated` so nobody mistakes it for a timetable.
"""

import csv
import io
import logging
import threading
import time
import zipfile
from pathlib import Path

from dealcourier.geo.base import (MIN_INTERVAL, GeoProvider, cached, haversine_km, json_of,
                                  point_key, request)

logger = logging.getLogger("dealcourier.geo.world")

PHOTON = "https://photon.komoot.io/api/"
OSRM = "https://routing.openstreetmap.de/routed-{profile}/route/v1/driving/{a};{b}"
OSRM_PROFILE = {"car": "car", "bike": "bike", "walk": "foot"}
GEONAMES = "https://download.geonames.org/export/zip/{cc}.zip"
BUNDLED = Path(__file__).parent.parent / "data" / "postcodes"
MIN_INTERVAL.update({"photon.komoot.io": 1.0, "routing.openstreetmap.de": 1.0, "overpass": 2.0})

# Straight line -> minutes when nothing better answers: (detour factor, km/h,
# fixed minutes). Transit is the v1 rule of thumb: waits and transfers dominate.
ESTIMATE = {"car": (1.3, 50, 4), "bike": (1.25, 15, 0), "walk": (1.3, 4.8, 0)}


# ─── Postcodes ──────────────────────────────────────────────────

def _norm(code) -> str:
    return "".join(str(code or "").split()).upper()


def download_postcodes(cc: str, dest: Path) -> Path | None:
    """Fetch GeoNames' table for one country into `dest/<CC>.csv`.

    A code can appear several times (post-office variants of one town); the
    rows are averaged so the point lands mid-area, and the shortest name is
    kept ("Aarau", not "Aarau 1").
    """
    r = request("GET", GEONAMES.format(cc=cc), "download.geonames.org", timeout=60,
                follow_redirects=True)
    if r is None:
        return None
    try:
        rows = zipfile.ZipFile(io.BytesIO(r.content)).read(f"{cc}.txt").decode("utf-8")
    except (zipfile.BadZipFile, KeyError) as e:
        logger.warning(f"GeoNames {cc}: unreadable archive ({e})")
        return None
    merged: dict[str, list] = {}
    # country, postal_code, place, admin1..admin3 (+codes), lat, lon, accuracy
    for fields in (line.split("\t") for line in rows.splitlines()):
        if len(fields) < 11 or not fields[1].strip() or not fields[9] or not fields[10]:
            continue
        entry = merged.setdefault(_norm(fields[1]), [[], [], []])
        entry[0].append(fields[2].strip())
        entry[1].append(float(fields[9]))
        entry[2].append(float(fields[10]))
    dest.mkdir(parents=True, exist_ok=True)
    path = dest / f"{cc}.csv"
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(f"# Postal codes of {cc}. Source: GeoNames, {GEONAMES.format(cc=cc)}\n"
                 "# Licence: Creative Commons Attribution 4.0 (CC BY 4.0)\n"
                 "postcode,lat,lon,place\n")
        for code, (places, lats, lons) in sorted(merged.items()):
            place = min(places, key=len).replace(",", " ")
            fh.write(f"{code},{sum(lats) / len(lats):.4f},{sum(lons) / len(lons):.4f},{place}\n")
    logger.info(f"Downloaded {len(merged)} postcodes for {cc}")
    return path


def _data_dir() -> Path:
    try:
        from dealcourier.config import get_config

        return Path(get_config().database_path).parent / "postcodes"
    except Exception:
        return Path("data") / "postcodes"


class _Table:
    def __init__(self, path: Path):
        self.codes: dict[str, tuple[float, float]] = {}
        self.places: dict[str, tuple[float, float]] = {}
        self.names: dict[str, str] = {}
        with path.open(encoding="utf-8") as fh:
            for row in csv.DictReader(line for line in fh if not line.startswith("#")):
                try:
                    coords = (float(row["lat"]), float(row["lon"]))
                except (TypeError, ValueError):
                    continue
                self.codes[row["postcode"]] = coords
                self.names[row["postcode"]] = row["place"]
                # First occurrence wins: the file is code-sorted, and for a town
                # spanning several codes the lowest is usually the main one.
                self.places.setdefault(row["place"].strip().lower(), coords)


_tables: dict[str, _Table | None] = {}
_failed: dict[str, float] = {}          # country -> monotonic time of the last failed download
_tables_lock = threading.Lock()


def table(cc: str) -> _Table | None:
    """The country's postcodes, loading or downloading them on first use."""
    cc = cc.upper()
    with _tables_lock:
        if cc in _tables:
            return _tables[cc]
        path = next((p for p in (BUNDLED / f"{cc}.csv", _data_dir() / f"{cc}.csv") if p.exists()), None)
        if path is None:
            if time.monotonic() - _failed.get(cc, -1e9) < 3600:
                return None
            path = download_postcodes(cc, _data_dir())
            if path is None:
                _failed[cc] = time.monotonic()
                return None
        _tables[cc] = _Table(path)
        return _tables[cc]


def local_countries() -> list[str]:
    """Countries whose tables are on disk, bundled first."""
    found = [p.stem for d in (BUNDLED, _data_dir()) if d.exists() for p in sorted(d.glob("*.csv"))]
    return list(dict.fromkeys(found))


def _tables_for(countries: list[str] | None) -> list[tuple[str, _Table]]:
    """These countries' tables, or with None every table already on disk (no
    downloads on a guess)."""
    return [(cc, t) for cc in (countries or local_countries()) if (t := table(cc))]


def find_postcode(code, countries: list[str] | None) -> tuple[str, tuple[float, float]] | None:
    """(country, point) of a postal code. Deliberately no guessing (v1 once
    substituted the numerically nearest code, and four Jura towns collapsed
    onto one point): an unknown code is None and surfaces as "-"."""
    code = _norm(code)
    if not code:
        return None
    return next(((cc, t.codes[code]) for cc, t in _tables_for(countries) if code in t.codes), None)


def postcode(code, countries: list[str] | None) -> tuple[float, float] | None:
    hit = find_postcode(code, countries)
    return hit[1] if hit else None


def place(name: str | None, countries: list[str] | None) -> tuple[float, float] | None:
    """A town name, the fallback when there is no usable postcode."""
    key = str(name or "").strip().lower()
    if not key:
        return None
    # Listings often carry a region suffix, e.g. "Gossau SG" or "Wil (SG)".
    base = key.split("(")[0].strip()
    base = " ".join(base.split()[:-1]) if len(base.split()) > 1 else base
    for _, t in _tables_for(countries):
        hit = t.places.get(key) or t.places.get(base)
        if hit:
            return hit
    return None


def nearest_postcode(lat: float, lon: float, countries: list[str] | None) -> tuple[str, str] | None:
    """The (postcode, place) whose centroid is closest to a point. A linear
    scan, microseconds per few thousand rows, run per area, not per listing."""
    best = None
    for _, t in _tables_for(countries):
        for code, (plat, plon) in t.codes.items():
            d = haversine_km(lat, lon, plat, plon)
            if best is None or d < best[0]:
                best = (d, code, t.names[code])
    return best[1:] if best else None


# ─── Photon ─────────────────────────────────────────────────────

def _photon(text: str, country: str | None, limit: int) -> list[dict] | None:
    # Photon has no country filter: ask for more and filter here.
    data = json_of(request("GET", PHOTON, "photon.komoot.io",
                           params={"q": text, "limit": limit * 3 if country else limit}))
    if data is None:
        return None
    out = []
    for f in data.get("features") or []:
        p = f.get("properties") or {}
        cc = (p.get("countrycode") or "").upper()
        if country and cc != country.upper():
            continue
        lon, lat = (f.get("geometry") or {}).get("coordinates") or (None, None)
        if lat is None:
            continue
        street = " ".join(x for x in (p.get("street"), p.get("housenumber")) if x)
        town = " ".join(x for x in (p.get("postcode"), p.get("city")) if x)
        label = ", ".join(x for x in (p.get("name") if not street else None, street, town) if x)
        precision = ("address" if p.get("housenumber") else
                     "postcode" if p.get("type") == "postcode" else "place")
        out.append({"lat": lat, "lon": lon, "label": label or p.get("name") or text,
                    "precision": precision, "country": cc or None})
    return out[:limit]


def _estimate(a, b, mode: str) -> dict:
    km = haversine_km(*a, *b)
    if mode == "transit":
        return {"minutes": round(km * 3.2 + 8), "mode": mode, "estimated": True}
    detour, speed, fixed = ESTIMATE[mode]
    return {"minutes": round(km * detour / speed * 60 + fixed), "mode": mode, "estimated": True}


# ─── Overpass ───────────────────────────────────────────────────

AMENITY_QUERIES = {
    "supermarkets_600m": ('nwr["shop"~"^(supermarket|convenience)$"]', 600),
    "parks_800m": ('nwr["leisure"~"^(park|playground)$"]', 800),
    "schools_800m": ('nwr["amenity"~"^(school|kindergarten)$"]', 800),
    "restaurants_500m": ('nwr["amenity"~"^(restaurant|cafe|bar)$"]', 500),
}
# Overpass failing is the normal case at peak hours. After a failure it is left
# alone for a while rather than hammered once per listing.
_overpass_backoff_until = 0.0


def amenities(lat: float, lon: float, overpass_url: str) -> dict | None:
    def fetch():
        global _overpass_backoff_until
        if time.monotonic() < _overpass_backoff_until:
            return False, None
        parts = "".join(f'{selector}(around:{radius},{lat},{lon});out count;'
                        for selector, radius in AMENITY_QUERIES.values())
        r = request("POST", overpass_url, "overpass", timeout=30,
                    data={"data": f"[out:json][timeout:20];{parts}"})
        if r is None:
            _overpass_backoff_until = time.monotonic() + 600
            return False, None
        counts = [int((e.get("tags") or {}).get("total", 0))
                  for e in (json_of(r) or {}).get("elements") or [] if e.get("type") == "count"]
        if len(counts) != len(AMENITY_QUERIES):
            return False, None
        return True, dict(zip(AMENITY_QUERIES, counts))

    # ~100 m: amenity counts over 500-800 m barely move inside a block.
    return cached("amenities", point_key("amenities", lat, lon, 3), fetch, store_none=False)


class World(GeoProvider):
    countries = {"*"}

    def geocode(self, text, country):
        def fetch():
            hits = _photon(text, country, 1)
            return hits is not None, (hits[0] if hits else None)

        return cached("geocode", f"geocode:{country or '*'}:{text.lower()}", fetch)

    def search(self, text, country, limit):
        return _photon(text, country, limit) or []

    def travel(self, a, b, mode):
        profile = OSRM_PROFILE.get(mode)
        if profile:
            def fetch():
                url = OSRM.format(profile=profile, a=f"{a[1]},{a[0]}", b=f"{b[1]},{b[0]}")
                data = json_of(request("GET", url, "routing.openstreetmap.de",
                                       params={"overview": "false"}))
                if data is None:
                    return False, None
                routes = data.get("routes") or []
                return True, (round(routes[0]["duration"] / 60) if routes else None)

            minutes = cached("osrm", f"osrm:{profile}:{point_key('', *a, 3)}:{point_key('', *b, 3)}",
                             fetch)
            if minutes is not None:
                return {"minutes": minutes, "mode": mode}
        return _estimate(a, b, mode)

    def context(self, lat, lon, precision):
        from dealcourier.config import get_config

        amen = amenities(lat, lon, get_config().overpass_url)
        if amen is None:
            return {"missing": ["amenities (OpenStreetMap unavailable)"]}
        return {"amenities": amen}

    def map_layers(self):
        osm = '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
        return [
            {"id": "osm", "name": "OpenStreetMap", "type": "base", "max_zoom": 19,
             "url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png", "attribution": osm},
            {"id": "esri-imagery", "name": "Aerial (Esri)", "type": "base", "max_zoom": 19,
             "url": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
             "attribution": "Tiles &copy; Esri, Maxar, Earthstar Geographics"},
        ]
