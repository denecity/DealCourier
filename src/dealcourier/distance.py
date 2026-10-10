"""Distance from your location to a listing, by Swiss postal code.

Backed by the full GeoNames CH postal dataset bundled at
`data/swiss_postcodes.csv` (~3,400 postcodes). The previous implementation
hand-maintained ~445 codes and, when a code was missing, substituted the
*numerically* nearest known PLZ. Swiss PLZ numbers are only loosely
geographic, so that guessed badly: Porrentruy, Courtedoux, Courtemaîche and
Bassecourt — four towns spread across the Jura — all collapsed onto a single
coordinate and reported the same 101.3 km. Roughly half of all scraped
listings were getting a guessed distance.

Data source: GeoNames, https://download.geonames.org/export/zip/CH.zip
Licence: Creative Commons Attribution 4.0 (CC BY 4.0)
Refresh with `python scripts/update_postcodes.py`.
"""

import csv
import logging
import math
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger("dealcourier.distance")

_DATA_FILE = Path(__file__).parent / "data" / "swiss_postcodes.csv"

# Zurich HB — the default origin when none is configured.
DEFAULT_ORIGIN_PLZ = "8001"
DEFAULT_ORIGIN = (47.3769, 8.5417)

_postcodes: dict[str, tuple[float, float]] | None = None
_places: dict[str, tuple[float, float]] | None = None


def _load() -> tuple[dict[str, tuple[float, float]], dict[str, tuple[float, float]]]:
    """Load the bundled dataset once, keyed by PLZ and by lowercased place name."""
    global _postcodes, _places
    if _postcodes is not None and _places is not None:
        return _postcodes, _places

    postcodes: dict[str, tuple[float, float]] = {}
    places: dict[str, tuple[float, float]] = {}
    try:
        with _DATA_FILE.open(encoding="utf-8") as fh:
            rows = csv.DictReader(line for line in fh if not line.startswith("#"))
            for row in rows:
                try:
                    coords = (float(row["lat"]), float(row["lon"]))
                except (TypeError, ValueError):
                    continue
                postcodes[row["plz"]] = coords
                place = (row.get("place") or "").strip().lower()
                # First occurrence wins: the file is PLZ-sorted, and for a town
                # spanning several codes the lowest is the main one.
                if place and place not in places:
                    places[place] = coords
    except FileNotFoundError:
        logger.error(
            f"Postcode dataset missing at {_DATA_FILE}. Distances will be "
            f"unavailable. Run scripts/update_postcodes.py to regenerate it."
        )

    _postcodes, _places = postcodes, places
    logger.debug(f"Loaded {len(postcodes)} postcodes, {len(places)} place names")
    return _postcodes, _places


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in km between two lat/lon points."""
    R = 6371.0  # Earth radius in km
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(dlon / 2) ** 2
    )
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


@lru_cache(maxsize=8192)
def coords_for_postcode(postcode: str | None) -> tuple[float, float] | None:
    """Coordinates for a Swiss 4-digit PLZ, or None if it isn't in the dataset.

    Deliberately does NOT guess. A wrong distance is worse than no distance:
    it silently passes or fails a max-distance filter, and the listing card
    shows a number the user has no reason to doubt. Unknown codes return None
    and surface as "-" in the UI.
    """
    if not postcode:
        return None
    plz = str(postcode).strip()
    if not (plz.isdigit() and len(plz) == 4):
        return None
    return _load()[0].get(plz)


@lru_cache(maxsize=8192)
def coords_for_place(name: str | None) -> tuple[float, float] | None:
    """Coordinates for a town name — the fallback when a PLZ is missing.

    Scrapers do sometimes yield a location name with no usable postcode, and a
    name match is real information rather than a guess.
    """
    if not name:
        return None
    key = str(name).strip().lower()
    if not key:
        return None
    places = _load()[1]
    hit = places.get(key)
    if hit:
        return hit
    # Listings often carry a canton suffix, e.g. "Gossau SG" or "Wil (SG)".
    base = key.split("(")[0].strip()
    base = " ".join(base.split()[:-1]) if len(base.split()) > 1 else base
    return places.get(base)


def resolve_coords(
    postcode: str | None = None, place: str | None = None
) -> tuple[float, float] | None:
    """Best available coordinates: exact PLZ first, then town name."""
    return coords_for_postcode(postcode) or coords_for_place(place)


_plz_names: dict[str, str] | None = None


def nearest_postcode(lat: float, lon: float) -> tuple[str, str] | None:
    """The (PLZ, place) whose centroid is closest to a point.

    A linear scan over ~3,400 rows, which is microseconds and runs once per
    search area, not per listing -- not worth a spatial index.
    """
    global _plz_names
    postcodes = _load()[0]
    if not postcodes:
        return None
    if _plz_names is None:
        names: dict[str, str] = {}
        try:
            with _DATA_FILE.open(encoding="utf-8") as fh:
                for row in csv.DictReader(l for l in fh if not l.startswith("#")):
                    names.setdefault(row["plz"], (row.get("place") or "").strip())
        except FileNotFoundError:
            pass
        _plz_names = names
    best = min(
        postcodes.items(),
        key=lambda item: haversine_km(lat, lon, item[1][0], item[1][1]),
    )
    return best[0], _plz_names.get(best[0], "")


def get_origin() -> tuple[float, float]:
    """Configured home coordinates, falling back to Zurich HB."""
    try:
        from dealcourier.config import get_config

        plz = (get_config().home_postcode or "").strip()
    except Exception:
        plz = ""

    if plz:
        coords = coords_for_postcode(plz)
        if coords:
            return coords
        logger.warning(
            f"home_postcode {plz!r} is not a known Swiss PLZ; "
            f"measuring from Zurich ({DEFAULT_ORIGIN_PLZ}) instead"
        )
    return DEFAULT_ORIGIN


def distance_km(postcode: str | None, place: str | None = None) -> float | None:
    """Distance in km from the configured home location to a listing.

    Returns None when the location can't be resolved, rather than guessing.
    """
    coords = resolve_coords(postcode, place)
    if coords is None:
        return None
    origin_lat, origin_lon = get_origin()
    return round(haversine_km(origin_lat, origin_lon, coords[0], coords[1]), 1)


# Back-compat alias: the origin is configurable now, so the name is a misnomer.
def distance_from_zurich(postcode: str | None) -> float | None:
    """Deprecated — use distance_km(postcode, place)."""
    return distance_km(postcode)
