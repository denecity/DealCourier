"""The geo layer (v3 stage 5): postcodes, providers, travel, the location report.

Postcode tests pin what stopped v1's worst bug: the old table covered ~445
Swiss codes and substituted the *numerically* nearest one for the rest, so
6430 Schwyz (39 km from Zurich) became a Ticino code 156 km away. Real
coverage, and no guessing.
"""

import io
import json
import zipfile
from pathlib import Path

import pytest

from dealcourier import geo
from dealcourier.geo import ch, world
from dealcourier.realestate import location
from dealcourier.pipeline.config import Anchor

ZURICH = (47.3769, 8.5417)
FIXTURES = Path(__file__).parent / "fixtures" / "geo"


# ─── Postcodes ──────────────────────────────────────────────────

def test_bundled_tables_cover_switzerland_and_liechtenstein():
    assert len(world.table("CH").codes) > 3000
    assert len(world.table("CH").places) > 1000
    assert set(world.local_countries()) >= {"CH", "LI"}


@pytest.mark.parametrize("plz", ["8001", "1201", "6900", "7000", "3900", "6430", "2900", "4950",
                                 "9490"])  # Vaduz: LI shares the Swiss postal system
def test_known_postcodes_resolve(plz):
    assert geo.postcode(plz, "CH") is not None
    assert geo.postcode(plz) is not None        # no country: every table on disk


def test_schwyz_is_not_confused_with_ticino():
    assert 30 < geo.haversine_km(*ZURICH, *geo.postcode("6430", "CH")) < 50


def test_neighbouring_towns_get_distinct_points():
    """Four Jura towns once collapsed onto one coordinate."""
    points = {plz: geo.postcode(plz, "CH") for plz in ("2900", "2905", "2923", "2854")}
    assert None not in points.values() and len(set(points.values())) == 4


@pytest.mark.parametrize("value", ["0000", "79713", "abcd", "", None])
def test_unknown_codes_are_none_rather_than_a_guess(value):
    assert geo.postcode(value, "CH") is None
    assert geo.postcode(value) is None


def test_place_names():
    assert geo.place("Winterthur", "CH") is not None
    assert geo.place("zürich", "CH") == geo.place("Zürich", "CH")
    assert geo.place("Gossau SG", "CH") is not None      # canton suffix
    assert geo.place("Vaduz", "CH") is not None          # through the LI table


def test_nearest_postcode():
    assert geo.nearest_postcode(*ZURICH, "CH")[0].startswith("800")


def test_haversine():
    assert 220 < geo.haversine_km(*ZURICH, 46.2044, 6.1432) < 228   # Zurich HB - Geneva
    assert geo.haversine_km(47.0, 8.0, 47.0, 8.0) == 0
    assert geo.haversine_km(47, 8, 46, 7) == pytest.approx(geo.haversine_km(46, 7, 47, 8))


# ─── Another country, through the global provider ───────────────

class Reply:
    def __init__(self, data=None, content=b""):
        self.data, self.content = data, content

    def json(self):
        return self.data


def geonames_zip(cc, rows):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(f"{cc}.txt", "\n".join(
            "\t".join([cc, code, name, "", "", "", "", "", "", str(lat), str(lon), "4"])
            for code, name, lat, lon in rows))
    return buf.getvalue()


@pytest.fixture()
def germany(db, monkeypatch):
    """Photon, OSRM and GeoNames answering for Berlin; every request recorded."""
    calls = []

    def request(method, url, host, timeout=20, **kw):
        calls.append(host)
        if host == "download.geonames.org":
            return Reply(content=geonames_zip("DE", [("10115", "Berlin", 52.532, 13.3846),
                                                     ("10117", "Berlin", 52.5166, 13.3872)]))
        if host == "photon.komoot.io":
            return Reply({"features": [
                {"geometry": {"coordinates": [8.54, 47.37]}, "properties": {"countrycode": "CH"}},
                {"geometry": {"coordinates": [13.3777, 52.5163]}, "properties": {
                    "countrycode": "DE", "street": "Pariser Platz", "housenumber": "1",
                    "postcode": "10117", "city": "Berlin", "type": "house"}}]})
        if host == "routing.openstreetmap.de":
            return Reply({"routes": [{"duration": 1260}]})
        return None

    monkeypatch.setattr(world, "request", request)
    monkeypatch.setattr(world, "_tables", {})
    return calls


def test_a_german_address_geocodes_and_gets_travel_times(germany):
    hit = geo.geocode("Pariser Platz 1, 10117 Berlin", "DE")
    assert hit["country"] == "DE" and hit["precision"] == "address"
    assert hit["lat"] == pytest.approx(52.5163)
    assert hit["label"] == "Pariser Platz 1, 10117 Berlin"
    office = (52.5250, 13.3690)
    car = geo.travel((hit["lat"], hit["lon"]), office, "car", "DE")
    assert car["minutes"] == 21 and not car.get("estimated")
    # No worldwide timetable router: a labelled estimate, never a gap.
    transit = geo.travel((hit["lat"], hit["lon"]), office, "transit", "DE")
    assert transit["estimated"] and transit["minutes"] > 0
    # Cached: asking again costs nothing.
    before = len(germany)
    geo.geocode("Pariser Platz 1, 10117 Berlin", "DE")
    geo.travel((hit["lat"], hit["lon"]), office, "car", "DE")
    assert len(germany) == before


def test_travel_falls_back_to_an_estimate_when_the_router_is_down(db, monkeypatch):
    monkeypatch.setattr(world, "request", lambda *a, **kw: None)
    bike = geo.travel((52.52, 13.38), (52.50, 13.30), "bike", "DE")
    assert bike["estimated"] and bike["mode"] == "bike" and 15 < bike["minutes"] < 40


def test_a_new_countrys_postcodes_download_once(germany, tmp_path):
    assert geo.postcode("10115", "DE") == (52.532, 13.3846)
    assert geo.postcode("10117", "DE") is not None
    assert germany.count("download.geonames.org") == 1
    assert (tmp_path / "data" / "postcodes" / "DE.csv").exists()    # beside database_path
    assert "DE" in world.local_countries()


def test_resolve_finds_a_typed_postcode_or_address(germany):
    assert geo.resolve("8001")["country"] == "CH"
    assert geo.resolve("9490", "CH")["country"] == "LI"
    assert geo.resolve("Pariser Platz 1, 10117 Berlin", "DE")["country"] == "DE"


def test_a_country_without_provider_gets_world_context_only(db, monkeypatch):
    monkeypatch.setattr(world, "amenities", lambda lat, lon, url: {"parks_800m": 2})
    assert geo.context(52.52, 13.38, "address", "DE") == {"amenities": {"parks_800m": 2},
                                                           "missing": []}


def test_map_layers_follow_the_countries():
    def names(countries):
        return {layer["name"] for layer in geo.map_layers(countries)}

    assert "OpenStreetMap" in names(["DE"]) and "Aerial (Esri)" in names(["DE"])
    assert "Road noise (day)" not in names(["DE"])
    assert {"Road noise (day)", "OpenStreetMap", "Aerial (Esri)"} <= names(["CH"])
    bases = {layer["name"] for layer in geo.map_layers(["CH"]) if layer["type"] == "base"}
    assert bases == {"OpenStreetMap", "Aerial (Esri)"}


# ─── The Swiss location report, unchanged by the move ───────────

CASES = [
    {"lat": 47.3769, "lon": 8.5417, "precision": "exact", "home": [47.40, 8.50],
     "anchors": [{"label": "ETH", "lat": 47.3763, "lon": 8.5476, "max_minutes": 20},
                 {"label": "Winterthur", "lat": 47.4999, "lon": 8.7241, "max_minutes": 30}]},
    {"lat": 47.4131, "lon": 8.5320, "precision": "postcode", "home": [47.3769, 8.5417],
     "anchors": [{"label": "Gym", "lat": 47.39, "lon": 8.51}], "amenities_down": True},
    {"lat": 46.0037, "lon": 8.9511, "precision": "address", "home": [47.3769, 8.5417],
     "anchors": [{"label": "Nowhere", "lat": 45.0, "lon": 7.0, "max_minutes": 60}]},
]


def test_swiss_reports_match_the_v1_fixture(db, monkeypatch):
    """`ch_reports.json` was recorded from v1's realestate/location.py with the
    same service answers stubbed in: the report and its prompt text must not
    change when the services move behind the provider interface."""
    def put(name, fn):
        monkeypatch.setattr(ch, name, fn)

    put("oev_class", lambda lat, lon: {"checked": True, "class": "B", "label": "B: gute Erschliessung"}
        if lat > 47 else {"checked": False, "class": None})
    put("noise_db", lambda lat, lon, layer: {"ch.bafu.laerm-strassenlaerm_tag": 58.2,
                                             "ch.bafu.laerm-strassenlaerm_nacht": 49.0}.get(layer))
    put("building", lambda lat, lon: {"year_built": 1965, "storeys": 5, "dwellings": 12,
                                      "footprint_m2": 400, "heating": "heat pump", "address": "X 1"}
        if lat > 47 else None)
    put("nearest_stops", lambda lat, lon, limit=3: None if lat < 45.5 else [
        {"id": f"{round(lat, 2)}", "name": f"Stop {round(lat, 2)}", "distance_m": 150},
        {"id": "9", "name": "Other", "distance_m": 400}][:limit])
    put("route", lambda a, b: {"minutes": 0, "transfers": 0} if a == b else {"minutes": 18, "transfers": 1})
    expected = json.loads((FIXTURES / "ch_reports.json").read_text(encoding="utf-8"))
    for case, want in zip(CASES, expected, strict=True):
        down = case.get("amenities_down")
        monkeypatch.setattr(world, "amenities", lambda lat, lon, url, down=down: None if down else {
            "supermarkets_600m": 3, "parks_800m": 2, "schools_800m": 1, "restaurants_500m": 7})
        anchors = [Anchor(**a) for a in case["anchors"]]
        report = location.build_report(case["lat"], case["lon"], case["precision"],
                                       home=tuple(case["home"]), country="CH")
        report["commutes"] = location.commutes(case["lat"], case["lon"], anchors, "CH")
        report = json.loads(json.dumps(report))     # tuples -> lists, as stored
        assert report == want["report"]
        assert location.report_text(report) == want["text"]
