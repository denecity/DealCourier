"""Postcode → distance resolution.

The old implementation covered ~445 of Switzerland's postcodes and, when a
code was missing, substituted the *numerically* nearest known PLZ. Swiss PLZ
numbers are only loosely geographic, so PLZ 6430 (Schwyz, 39 km away) fell
back to a 6xxx code in Ticino and was reported as 156 km. These tests pin the
properties that stopped that: real coverage, and no guessing.
"""

import pytest

from dealcourier.config import load_config
from dealcourier.distance import (
    DEFAULT_ORIGIN,
    coords_for_place,
    coords_for_postcode,
    distance_km,
    get_origin,
    haversine_km,
    _load,
)


@pytest.fixture(autouse=True)
def _config(tmp_path):
    load_config(str(tmp_path / "config.yaml"))


# ─── Dataset coverage ──────────────────────────────────────

def test_dataset_covers_the_country():
    postcodes, places = _load()
    # ~3,375 CH + LI codes. The old hand-maintained table had 445.
    assert len(postcodes) > 3000
    assert len(places) > 1000


@pytest.mark.parametrize("plz", [
    "8001",  # Zurich
    "1201",  # Geneva
    "6900",  # Lugano
    "7000",  # Chur
    "3900",  # Brig
    "6430",  # Schwyz — the case that was 117 km wrong
    "2900",  # Porrentruy
    "4950",  # Huttwil
    "9490",  # Vaduz (Liechtenstein, Swiss-format code)
])
def test_known_postcodes_resolve(plz):
    assert coords_for_postcode(plz) is not None


# ─── The bug that motivated the rewrite ──────────────────────

def test_schwyz_is_not_confused_with_ticino():
    """6430 Schwyz is ~39 km from Zurich; the old numeric fallback said 156 km
    because it substituted a 6xxx code in Ticino."""
    d = distance_km("6430")
    assert d is not None
    assert 30 < d < 50, f"Schwyz should be ~39 km from Zurich, got {d}"


def test_neighbouring_towns_get_distinct_distances():
    """Four Jura towns all collapsed onto one coordinate and reported an
    identical 101.3 km."""
    distances = {plz: distance_km(plz) for plz in ("2900", "2905", "2923", "2854")}
    assert all(d is not None for d in distances.values())
    assert len(set(distances.values())) > 1, f"all identical: {distances}"


# ─── No guessing ──────────────────────────────────────

@pytest.mark.parametrize("value", [
    "0000",      # not a real Swiss PLZ
    "79713",     # German 5-digit code
    "abcd",
    "",
    None,
])
def test_unknown_input_returns_none_rather_than_a_guess(value):
    """A wrong distance silently passes or fails a max-distance filter; None
    surfaces as '-' in the UI instead."""
    assert coords_for_postcode(value) is None
    assert distance_km(value) is None


# ─── Town-name fallback ──────────────────────────────────────

def test_place_name_resolves_when_postcode_is_missing():
    assert coords_for_place("Winterthur") is not None
    assert distance_km(None, "Winterthur") is not None


def test_place_name_is_case_insensitive():
    assert coords_for_place("zürich") == coords_for_place("Zürich")


def test_place_name_tolerates_canton_suffix():
    """Listings often carry a canton suffix, e.g. 'Gossau SG'."""
    assert coords_for_place("Gossau SG") is not None


def test_postcode_wins_over_place_name():
    """The PLZ is the precise signal; the name is only a fallback."""
    by_plz = distance_km("6900")                    # Lugano
    both = distance_km("6900", "Winterthur")        # conflicting name
    assert both == by_plz


# ─── Origin ──────────────────────────────────────

def test_default_origin_is_zurich():
    """Defaults to home_postcode 8001, resolved from the dataset — so the
    coordinates come from the data, not the hardcoded DEFAULT_ORIGIN constant
    (which is only the fallback for an unresolvable code)."""
    lat, lon = get_origin()
    assert haversine_km(lat, lon, *DEFAULT_ORIGIN) < 2
    assert distance_km("8001") < 2


def test_origin_is_configurable(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text('home_postcode: "6900"\n', encoding="utf-8")   # Lugano
    load_config(str(cfg_path))
    # Measured from Lugano, Lugano is ~0 km and Zurich is far.
    assert distance_km("6900") < 2
    assert distance_km("8001") > 100


def test_unknown_origin_falls_back_to_zurich(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text('home_postcode: "0000"\n', encoding="utf-8")
    load_config(str(cfg_path))
    assert get_origin() == DEFAULT_ORIGIN


# ─── Maths ──────────────────────────────────────

def test_haversine_against_known_distance():
    # Zurich HB → Geneva Cornavin is ~224 km great-circle.
    d = haversine_km(47.3769, 8.5417, 46.2044, 6.1432)
    assert 215 < d < 235


def test_distance_is_symmetric_and_zero_at_origin():
    assert haversine_km(47.0, 8.0, 47.0, 8.0) == 0
    assert haversine_km(47.0, 8.0, 46.0, 7.0) == pytest.approx(
        haversine_km(46.0, 7.0, 47.0, 8.0)
    )
