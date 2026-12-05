"""The geo layer (v3 roadmap §5): one interface, a provider per country.

A listing's or place's country picks its provider; the global provider
(`world.World`) fills whatever the country provider cannot answer, so every
country gets postcodes, geocoding, travel times (routed or estimated) and a
base map, and countries with a provider get more (Switzerland: timetable
commutes, noise, transit class, building register, noise and transit map overlays).
Callers use only the functions below, never a provider directly.
"""

from dealcourier.geo import world
from dealcourier.geo.base import MODES, WALK_M_PER_MIN, GeoProvider, haversine_km
from dealcourier.geo.ch import Swiss

GLOBAL = world.World()
PROVIDERS: list[GeoProvider] = [Swiss()]

__all__ = ["MODES", "GeoProvider", "haversine_km", "provider", "geocode", "search", "postcode",
           "place", "nearest_postcode", "resolve", "travel", "context", "map_layers"]


def provider(country: str | None) -> GeoProvider | None:
    country = (country or "").upper()
    return next((p for p in PROVIDERS if country in p.countries), None)


def _chain(country: str | None) -> list[GeoProvider]:
    own = provider(country)
    return [own, GLOBAL] if own else [GLOBAL]


def _postal(country: str | None) -> list[str] | None:
    """The postcode tables a country's codes may come from (a provider can
    span a postal union); None = every table on disk."""
    own = provider(country)
    return sorted(own.countries) if own else ([country.upper()] if country else None)


def geocode(text: str, country: str | None = None) -> dict | None:
    """-> {lat, lon, label, precision, country}. Not chained: a country
    provider's "no such address" is an answer, and asking the global one too
    would double every miss."""
    text = (text or "").strip()
    return (provider(country) or GLOBAL).geocode(text, country) if len(text) >= 3 else None


def search(text: str, country: str | None = None, limit: int = 6) -> list[dict]:
    """Autocomplete for editors; interactive, so not cached."""
    text = (text or "").strip()
    return ((provider(country) or GLOBAL).search(text, country, limit) or []) if len(text) >= 2 else []


def postcode(code, country: str | None = None) -> tuple[float, float] | None:
    return world.postcode(code, _postal(country))


def place(name: str | None, country: str | None = None) -> tuple[float, float] | None:
    return world.place(name, _postal(country))


def nearest_postcode(lat: float, lon: float, country: str | None = None) -> tuple[str, str] | None:
    return world.nearest_postcode(lat, lon, _postal(country))


def resolve(text: str, country: str | None = None) -> dict | None:
    """A postcode or an address typed by a person -> {lat, lon, country, label}.
    Their own country first, then anywhere."""
    hit = world.find_postcode(text, _postal(country)) or world.find_postcode(text, None)
    if hit:
        return {"lat": hit[1][0], "lon": hit[1][1], "country": hit[0], "label": str(text).strip()}
    return geocode(text, country) or (geocode(text) if country else None)


def travel(a: tuple, b: tuple, mode: str = "transit", country: str | None = None) -> dict:
    """Minutes from a to b -> {minutes, mode, straight_km, [estimated, ...]}.

    Always answers: the global provider ends in a labelled estimate, which is
    better than a gap in the one number people look at first.
    """
    km = haversine_km(*a, *b)
    out = {"straight_km": round(km, 2)}
    if mode == "transit" and km < 0.9:
        return {**out, "minutes": round(km * 1000 * 1.3 / WALK_M_PER_MIN), "mode": "walk"}
    for p in _chain(country):
        hit = p.travel(a, b, mode)
        if hit:
            return {**out, **hit}
    return out  # unreachable: the global provider always answers


def context(lat: float, lon: float, precision: str | None, country: str | None = None) -> dict:
    """Every provider's context for the point, merged; `missing` lists the gaps."""
    out: dict = {}
    missing: list[str] = []
    for p in _chain(country):
        part = dict(p.context(lat, lon, precision))
        missing += part.pop("missing", [])
        out.update(part)
    out["missing"] = missing
    return out


def map_layers(countries=()) -> list[dict]:
    """Base maps and overlays for a map showing these countries."""
    providers = [GLOBAL] + [p for p in PROVIDERS if p.countries & {c.upper() for c in countries if c}]
    return [layer for p in providers for layer in p.map_layers()]
