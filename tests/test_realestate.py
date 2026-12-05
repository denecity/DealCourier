"""Property hunts: source parsing, criteria, comparables, dedupe, evaluation, API.

The fixtures mirror the real responses captured while researching the sources
(docs/real-estate-spec.md), trimmed to the fields the code reads. Nothing here
touches the network: geo lookups, image downloads and the model are stubbed.
"""

import base64
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

import conftest
from conftest import as_admin, load_item, v1_listing
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dealcourier import intake, pipeline
from dealcourier.db import hunts
from dealcourier.db.engine import get_session
from dealcourier.db.models import Judgement, Listing, SearchItem
from dealcourier.realestate import market, scrape
from dealcourier.pipeline import presets
from dealcourier.pipeline.config import Criteria
from dealcourier.pipeline.rules import Rules
from dealcourier.connectors import Query, Sighting
from dealcourier.connectors.base import classify, parse_area, parse_price, parse_rooms
from dealcourier.connectors.flatfox import Flatfox, bbox, category_of
from dealcourier.connectors.realadvisor import (
    RealAdvisor,
    card_urls,
    extract_listings,
    rsc_blob,
    slug_candidates,
    slugify,
)
from dealcourier.connectors.tutti import Tutti
from dealcourier.timeutil import utc_now

ZURICH = (47.3769, 8.5417)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Every geo service answers "no data" unless a test says otherwise."""
    from dealcourier import geo
    from dealcourier.geo import ch, world

    monkeypatch.setattr(geo, "geocode", lambda text, country=None: None)
    monkeypatch.setattr(ch, "oev_class", lambda lat, lon: {"checked": True, "class": "B"})
    monkeypatch.setattr(ch, "noise_db", lambda lat, lon, layer: 55.0 if "strassen" in layer else 30.0)
    monkeypatch.setattr(ch, "building", lambda lat, lon: {"year_built": 1965, "heating": "gas"})
    monkeypatch.setattr(ch, "nearest_stops", lambda lat, lon, limit=3: [
        {"id": "1", "name": "Stop", "distance_m": 120}])
    monkeypatch.setattr(world, "amenities", lambda lat, lon, url: None)
    monkeypatch.setattr(geo, "travel", lambda a, b, mode="transit", country=None: {
        "minutes": 25, "transfers": 1, "mode": "transit"})


def make_hunt(features=(), **criteria) -> int:
    """A flat hunt; `features` are must-haves (required yes/no markers)."""
    base = {"offer_type": "rent", "categories": ["apartment"],
            "areas": [{"label": "Zürich", "lat": ZURICH[0], "lon": ZURICH[1], "radius_km": 5}]}
    base.update(criteria)
    _, flat = presets.preset("flat")
    asked = {"balcony": "Does it have a private balcony, terrace or loggia?"}
    must = [{"name": f, "type": "yes/no", "question": asked.get(f, f"{f}?"), "require": True,
             "sources": ["alert", "text", "photos"]} for f in features]
    session = get_session()
    try:
        item = SearchItem(name="Flat", property_criteria=base, platforms=["flatfox"],
                          config={**flat["config"], "markers": must + flat["config"]["markers"]},
                          created_at=utc_now(), updated_at=utc_now())
        session.add(item)
        session.commit()
        return item.id
    finally:
        session.close()


def add_listing(session, hunt, **kw) -> int:
    """A flat in `hunt`, given in v1 fields; returns its id."""
    defaults = dict(
        platform="flatfox", title="Flat", price=2000, latitude=ZURICH[0], longitude=ZURICH[1],
        geo_precision="exact", rooms=3.5, living_area_m2=80.0,
        property_details={"offer_type": "rent", "category": "apartment"},
    )
    return conftest.add_listing(session, hunt, **{**defaults, **kw})


def same_flat(copy_id, original_id):
    """Link two stored listings into one entity, the original displayed."""
    session = get_session()
    intake.link(session, session.get(Listing, copy_id), session.get(Listing, original_id))
    session.commit()
    session.close()


# ─── Text parsing ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("text, rooms", [
    ("Helle 3.5-Zimmer-Wohnung", 3.5), ("2½ Zi. Whg", 2.5), ("4,5 Zimmer", 4.5),
    ("Appartement 3 pièces", 3.0), ("Studio in Oerlikon", None), ("Wohnung", None),
    ("Untermiete 2-1/2 Zimmer Wohnung", 2.5), ("3 1/2 Zi.", 3.5),
])
def test_parse_rooms(text, rooms):
    assert parse_rooms(text) == rooms


def test_parse_area_ignores_balcony_sized_numbers():
    assert parse_area("Balkon 6 m2, Wohnfläche 78 m²") == 78.0
    assert parse_area("ca. 65qm") == 65.0


@pytest.mark.parametrize("text, value", [
    ("1'890.- pro Monat", 1890), ("CHF 2’450.–/Mt.", 2450), ("2450", 2450), ("", None),
])
def test_parse_rent(text, value):
    assert parse_price(text) == value


# ─── Criteria and rules ────────────────────────────────────────────────────

def gate(component: str, item, criteria: dict):
    """(passed, reason) from a rules component of a hunt with these criteria."""
    hunt = SearchItem(property_criteria=criteria)
    presets.fill(hunt)   # what a hunt inserted with these criteria runs on
    Rules(component, set()).run(item, SimpleNamespace(hunt=hunt))
    return item.state != "rejected", getattr(item, "reject_reason", None)


def prefilter(listing, criteria: dict):
    listing.state = "new"
    return gate("rules", listing, criteria)


def location_limits(report: dict, criteria: dict):
    return gate("location_rules", SimpleNamespace(geo_report=report, state="new"), criteria)


def test_criteria_drop_junk_and_clamp():
    c = Criteria.from_dict({
        "offer_type": "lease", "categories": ["castle", "room"],
        "areas": [{"label": "x", "lat": "47.1", "lon": 8.2, "radius_km": 500}, {"lat": None}],
        "min_oev_class": "b", "price_max": "2800",
    })
    assert c.offer_type == "rent"
    assert c.categories == ["room"]
    assert len(c.areas) == 1 and c.areas[0].radius_km == 60.0
    assert c.min_oev_class == "B"
    assert c.price_max == 2800


def test_prefilter_unknown_size_passes_known_size_is_checked(db):
    c = {"rooms_min": 3, "price_max": 2500,
         "areas": [{"label": "z", "lat": ZURICH[0], "lon": ZURICH[1], "radius_km": 2}]}
    unknown = v1_listing(price=2000, rooms=None, living_area_m2=None, latitude=ZURICH[0],
                      longitude=ZURICH[1], property_details={"offer_type": "rent", "category": "apartment"})
    assert prefilter(unknown, c) == (True, None)
    small = v1_listing(price=2000, rooms=2.0, property_details={"offer_type": "rent"})
    assert prefilter(small, c)[0] is False
    far = v1_listing(price=2000, latitude=47.5, longitude=8.72, property_details={})
    assert prefilter(far, c) == (False, "outside every search area")
    temp = v1_listing(price=2000, property_details={"is_temporary": True})
    assert prefilter(temp, c)[0] is False


@pytest.mark.parametrize("title, temporary", [
    # Caught on the first live run: flagged nowhere by the portal, only in the title.
    ("Untermiete  2-1/2 Zimmer Wohnung befristet auf 6 Monate", True),
    ("Befristete (03.2027) Wohnung beim Bahnhof", True),
    ("Unbefristete 3-Zimmer-Wohnung", False),
    ("Wohnung, nicht befristet", False),
    ("Schöne 2.5 Zimmer Wohnung", False),
])
def test_temporary_lets_are_caught_from_the_text_on_every_source(db, title, temporary):
    c = {"exclude_temporary": True}
    listing = v1_listing(title=title, description="", price=1800, property_details={"offer_type": "rent"})
    assert (prefilter(listing, c) == (False, "temporary / sublet")) is temporary


@pytest.mark.parametrize("title, shared", [
    ("Two rooms for rent in shared apartment", True),
    ("WG-Zimmer zu vermieten in heller Altbauwohnung", True),
    ("Zimmer in WG an zentraler Lage", True),
    ("Grosszügige 2-Zimmer Wohnung in Oerlikon", False),
])
def test_wg_rooms_filed_as_flats_are_kept_out_of_flat_hunts(db, title, shared):
    flats = {"categories": ["apartment"], "exclude_temporary": False}
    listing = v1_listing(title=title, description="", price=1200,
                      property_details={"offer_type": "rent", "category": "apartment"})
    assert (prefilter(listing, flats) == (False, "room in a shared flat")) is shared
    # A hunt that wants rooms keeps them.
    rooms = {"categories": ["apartment", "room"], "exclude_temporary": False}
    assert prefilter(listing, rooms)[0] is True


def test_location_limits_unknowns_pass():
    c = {"max_road_noise_db": 58, "min_oev_class": "B"}
    assert location_limits({}, c) == (True, None)
    assert location_limits({"road_noise_db": 62}, c)[0] is False
    assert location_limits({"oev_class": "C", "oev_checked": True}, c)[0] is False
    assert location_limits({"oev_class": "A", "oev_checked": True}, c)[0] is True
    assert location_limits({"commutes": [{"label": "ETH", "minutes": 41, "max_minutes": 30}]}, c)[0] is False


# ─── flatfox ───────────────────────────────────────────────────────────────

FLATFOX_RECORD = {
    "pk": 86390299, "url": "/de/wohnung/neustadt-68-8200-schaffhausen/86390299/",
    "offer_type": "RENT", "object_category": "APARTMENT", "object_type": "APARTMENT",
    "price_display": 1980, "price_unit": "monthly", "rent_net": 1730, "rent_charges": 250,
    "rent_gross": 1980, "description_title": "Altstadtwohnung", "description": "Hell.",
    "surface_living": 34, "number_of_rooms": "1.5", "floor": 2,
    "attributes": [{"name": "balconygarden"}, {"name": "view"}, {"name": "garage"}],
    "is_furnished": False, "is_temporary": False, "zipcode": 8200, "city": "Schaffhausen",
    "public_address": "Neustadt 68, 8200 Schaffhausen", "latitude": 47.6962, "longitude": 8.6324,
    "moving_date_type": "dat", "moving_date": "2026-12-01", "published": "2026-09-24T08:39:56+02:00",
    # Unexpanded relation: a bare id, as the batched endpoint returns it.
    "cover_image": 50162560,
    "images": [{"url": "https://cdn.flatfox.ch/a.jpg", "url_listing_search": "/thumb/ff/a.jpg"},
               {"url": "/thumb/ff/b.jpg"}],
    "agency": {"name": "Verwaltung AG"}, "smg_id": "4003497889",
}


def test_flatfox_parse(db):
    listing = Flatfox().parse(FLATFOX_RECORD)
    d = listing.attributes
    assert listing.price == 1980 and d["rooms"] == 1.5 and d["living_area_m2"] == 34
    assert listing.geo_precision == "exact" and listing.price_period == "month"
    assert listing.url == "https://flatfox.ch/de/wohnung/neustadt-68-8200-schaffhausen/86390299/"
    # Relative image paths must not resolve against the dashboard's origin.
    assert d["thumbnail"] == "https://flatfox.ch/thumb/ff/a.jpg"
    assert listing.images == ["https://cdn.flatfox.ch/a.jpg", "https://flatfox.ch/thumb/ff/b.jpg"]
    assert d["features"] == ["balcony", "parking", "view"]
    assert d["rent_net"] == 1730 and d["available_from"] == "2026-12-01"
    assert d["smg_id"] == "4003497889"


def test_flatfox_category_and_bbox():
    assert category_of("SHARED", "SHARED_FLAT") == "room"
    assert category_of("APARTMENT", "SINGLE_ROOM") == "room"
    assert category_of("HOUSE", "CHALET") == "house"
    box = bbox({"label": "z", "lat": 47.0, "lon": 8.0, "radius_km": 11.1})
    assert box["north"] == pytest.approx(47.1) and box["south"] == pytest.approx(46.9)
    assert box["east"] - box["west"] > 0.2  # longitude degrees are shorter


# ─── RealAdvisor ───────────────────────────────────────────────────────────

def realadvisor_page(record: dict, description: str, card_href: str | None) -> str:
    """A search page shaped like the real one: RSC chunks plus card markup."""
    rows = ('81:["$","$L71","1",' + json.dumps({"listing": record}) + "]\n"
            + f"72:T{len(description.encode()):x}," + description)
    chunk = json.dumps(rows)[1:-1]
    storage = "https://storage.googleapis.com/aggregator-images/" + record["images"][0]["file_name"]
    encoded = base64.urlsafe_b64encode(storage.encode()).decode().rstrip("=")
    card = (f'<a class="x" href="{card_href}"><img src="https://img.realadvisor.ch/_/rs:fill:750:422:1:0/q:60/{encoded}"></a>'
            if card_href else "")
    return f'<html>{card}<script>self.__next_f.push([1,"{chunk}"])</script></html>'


RA_RECORD = {
    "id": 500260828, "created_at": "2026-10-05T07:01:56.685Z", "portal": "realadvisor",
    "title": "Grosszügige 3.5-Zimmer-Wohnung", "description": "$72",
    "gross_rent_monthly": 2800, "rent_net_monthly": None, "number_of_rooms": 3.5,
    "living_surface": 97, "address": "Binzmühlestrasse 191, Zürich, ZH, 8050",
    "postcode": "8050", "locality": "Zürich", "street_number": "191",
    "agency_name": "Stoop Immobilien AG", "lat": 47.413157, "lng": 8.53197,
    "gross_rent_m2yearly": 346.39, "state": "Zürich",
    "bullet_points": {"de": ["Moderne Küche"]},
    "images": [{"file_name": "IDX/smg/images/abc.png", "bucket_name": "aggregator-images"}],
}


def test_realadvisor_parses_rsc_and_joins_card_url(db):
    page = realadvisor_page(RA_RECORD, "Hell<br />und <b>ruhig</b> — Zürich",
                            "/de/mieten/wohnung/191-binzmuhlestrasse-8050-zurich-OOG4-4XPB")
    [listing] = RealAdvisor().parse_page(page, "rent", "apartment", "https://realadvisor.ch/s")
    assert listing.url.endswith("191-binzmuhlestrasse-8050-zurich-OOG4-4XPB")
    d = listing.attributes
    assert listing.price == 2800 and d["rooms"] == 3.5 and d["living_area_m2"] == 97
    # The "$72" reference resolves, with its byte length counted in UTF-8.
    assert "Hell\nund ruhig — Zürich" in listing.text
    assert listing.text.startswith("• Moderne Küche")
    assert listing.images[0].startswith("https://img.realadvisor.ch/_/rs:fill:1280:720")
    assert d["url_is_search_page"] is False


def test_realadvisor_falls_back_to_search_page_without_a_card(db):
    page = realadvisor_page(RA_RECORD, "x", None)
    [listing] = RealAdvisor().parse_page(page, "rent", "apartment", "https://realadvisor.ch/s")
    assert listing.url == "https://realadvisor.ch/s"
    assert listing.attributes["url_is_search_page"] is True


def test_realadvisor_slugs():
    assert slugify("Küsnacht ZH") == "kusnacht-zh"
    assert slug_candidates({"lat": 0, "lon": 0, "realadvisor_slug": "/kanton-zug/"}) == ["kanton-zug"]
    # Cities, then the nearest postcode, then the municipality's main postcode
    # (8401 is a secondary Winterthur code; RealAdvisor only knows 8400).
    candidates = slug_candidates({"lat": 47.4990, "lon": 8.7202})
    assert candidates[0] == "stadt-winterthur"
    assert "8400-winterthur" in candidates


def test_rsc_helpers_tolerate_junk():
    assert rsc_blob("<html>nothing</html>") == ""
    assert extract_listings('{"listing":{"id": broken') == []
    assert card_urls('<a href="/de/mieten/wohnung/x"><img src="https://img.realadvisor.ch/_/a/!!!"></a>') == {}


# ─── tutti ─────────────────────────────────────────────────────────────────

TUTTI_NODE = {
    "listingID": "83358360",
    "localization": {"title": "Möblierte 2.5-Zimmer-Wohnung Dietikon",
                     "body": "Befristete Untermiete, 60 m2, Balkon."},
    "postcodeInformation": {"postcode": "8953", "locationName": "Dietikon",
                            "canton": {"shortName": "ZH"}},
    "timestamp": "2026-10-05T23:07:46+02:00", "formattedPrice": "1'890.- pro Monat",
    "primaryCategory": {"categoryID": "realEstate"},
    "thumbnail": {"normalRendition": {"src": "https://c.tutti.ch/thumbnail/1.jpg"},
                  "retinaRendition": {"src": "https://c.tutti.ch/big/1.jpg"}},
    "seoInformation": {"deSlug": None},
}


def test_tutti_parse_real_estate_node(db):
    listing = Tutti().parse(TUTTI_NODE)
    d = listing.attributes
    assert listing.price == 1890  # "pro Monat" no longer drops the listing
    assert d["rooms"] == 2.5 and d["living_area_m2"] == 60.0
    assert listing.url == "https://www.tutti.ch/de/vi/83358360"
    assert d["is_temporary"] and d["is_furnished"] and d["offer_type"] == "rent"
    assert listing.lat is None  # located at store time


def test_tutti_keeps_other_categories_out_of_homes(db):
    other = Tutti().parse({**TUTTI_NODE, "primaryCategory": {"categoryID": "moving"}})
    assert "offer_type" not in other.attributes  # an item, which area queries drop


def test_tutti_studio_is_one_room_even_if_the_body_mentions_others(db):
    node = {**TUTTI_NODE, "localization": {"title": "Gemütliches Studio-Apartment",
                                           "body": "Wir bieten auch 10 x 2 Zimmer Wohnungen an."}}
    assert Tutti().parse(node).attributes["rooms"] == 1.0


def test_classify():
    assert classify("Schönes WG-Zimmer frei", 800) == ("rent", "room")
    assert classify("Einfamilienhaus zu verkaufen", 1_200_000) == ("buy", "house")
    assert classify("3.5 Zimmer Wohnung", 2100) == ("rent", "apartment")


# ─── Storing, locating, dedupe ─────────────────────────────────────────────

def raw(platform, pid, rooms=3.5, **kw):
    defaults = dict(source=platform, source_id=pid, title="Flat", price=2000, url="u",
                    lat=ZURICH[0], lon=ZURICH[1], geo_precision="exact",
                    attributes={"offer_type": "rent", "category": "apartment", "rooms": rooms})
    return Sighting(**{**defaults, **kw})


def store(hunt, sighting) -> list[int]:
    session = get_session()
    try:
        query = Query("area", {"lat": ZURICH[0], "lon": ZURICH[1], "radius_km": 5})
        return intake.ingest(session, intake.Batch([sighting], query, hunt,
                                                   source=sighting.source)).get(hunt, [])
    finally:
        session.close()


def test_store_links_a_cross_source_copy(db, monkeypatch):
    monkeypatch.setattr(pipeline, "submit", lambda pairs: None)
    hunt = make_hunt()
    [first] = store(hunt, raw("flatfox", "1"))
    # 10 m away, same rooms, price within 3%: the same flat on another portal.
    [second] = store(hunt, raw("realadvisor", "9", lat=ZURICH[0] + 0.00009, price=2040))
    # Different room count: a neighbour, not a copy.
    [third] = store(hunt, raw("tutti", "5", rooms=2.5))
    assert load_item(hunt, second).entity_id == first
    assert load_item(hunt, third).entity_id is None


def test_locate_falls_back_to_postcode(db):
    sighting = Sighting("tutti", "1", "u", "Wohnung", postcode="8050", place="Zürich")
    intake.locate(sighting)
    assert sighting.geo_precision == "postcode" and sighting.lat is not None


def test_locate_uses_a_street_address_near_the_postcode(db, monkeypatch):
    from dealcourier import geo

    monkeypatch.setattr(geo, "geocode", lambda text, country=None: {
        "lat": 47.4131, "lon": 8.5320, "precision": "address", "label": "Binzmühlestrasse 191 8050 Zürich"})
    sighting = Sighting("tutti", "1", "u", "Wohnung", text="An der Binzmühlestrasse 191 vermieten wir",
                        postcode="8050", place="Zürich")
    intake.locate(sighting)
    assert sighting.geo_precision == "address"
    assert sighting.address.startswith("Binzmühlestrasse")


def test_image_duplicate_needs_a_similar_price(db):
    hunt = make_hunt()
    session = get_session()
    original = add_listing(session, hunt, platform="flatfox", image_hash="ffff0000ffff0000", price=2000)
    copy = add_listing(session, hunt, platform="realadvisor", image_hash="ffff0000ffff0001", price=2050)
    other = add_listing(session, hunt, platform="tutti", image_hash="ffff0000ffff0000", price=3400)
    assert intake.same_photo(session, session.get(Listing, copy)).id == original
    # Same agency cover photo, different flat.
    assert intake.same_photo(session, session.get(Listing, other)) is None
    session.close()


# ─── Comparables ───────────────────────────────────────────────────────────

def test_comparables_median_and_position(db):
    hunt = make_hunt()
    session = get_session()
    for i, per_m2 in enumerate([25, 28, 30, 32, 34, 36, 38, 40, 45]):
        add_listing(session, hunt, price=per_m2 * 80, latitude=ZURICH[0] + i * 0.001)
    # Too old, wrong offer type and a parking spot must all be ignored.
    add_listing(session, hunt, price=400, scraped_at=utc_now() - timedelta(days=400))
    add_listing(session, hunt, price=900_000, property_details={"offer_type": "buy", "category": "apartment"})
    add_listing(session, hunt, price=150, living_area_m2=12)
    target = load_item(hunt, add_listing(session, hunt, price=2400, latitude=ZURICH[0] + 0.0005))
    result = market.comparables(session, target)
    assert result["n"] == 9 and result["radius_km"] == 1.5
    assert result["median_per_m2"] == 34.0
    assert result["expected_price"] == 2720
    assert result["own_per_m2"] == 30.0 and result["percentile"] == pytest.approx(2 / 9, abs=0.01)
    session.close()


def test_comparables_without_coordinates():
    assert market.comparables(None, v1_listing(price=1, property_details={"offer_type": "rent"})) == {
        "n": 0, "note": "no coordinates"}


# ─── Evaluation ────────────────────────────────────────────────────────────

def evaluate(monkeypatch, hunt, listing_id, rating=78, value=2600, balcony=True, extract=True):
    """Run the pipeline with the model answering; returns the calls made."""
    from dealcourier.realestate import images

    monkeypatch.setattr(images, "load_gallery", lambda urls, count: [])
    calls = conftest.fake_model(
        monkeypatch,
        extract={"is_relevant": True, "relevance_reason": "flat",
                 "answers": {"balcony": {"value": balcony, "reason": "balcony in text"},
                             "living_area_m2": {"value": 70}, "floor": {"value": 3}}} if extract else None,
        judge={"estimated_value": value, "confidence": 0.9, "pros": ["quiet"], "cons": [],
               "ratings": {"value": 70, "location": 80, "home": 75, "overall": rating},
               "reasoning": "ok"} if extract else None)
    pipeline.run_now(hunt, listing_id)
    return calls


def test_evaluation_passes_and_records_everything(db, monkeypatch):
    from dealcourier.ai.prompts import seed_default_prompts

    seed_default_prompts()
    hunt = make_hunt(features=["balcony"], min_score=70,
                     anchors=[{"label": "ETH", "lat": 47.3763, "lon": 8.5477, "max_minutes": 30}])
    session = get_session()
    lid = add_listing(session, hunt, living_area_m2=None, price=2400)
    session.close()

    calls = evaluate(monkeypatch, hunt, lid)
    done = load_item(hunt, lid)
    assert done.state == "passed" and done.rating_overall == 78
    assert done.rating_location == 80   # a column per rating criterion
    assert done.value_factor == round(2600 / 2400, 2)
    assert done.living_area_m2 == 70  # filled from the model's extraction
    assert done.geo_report["commutes"][0]["minutes"] == 25
    session = get_session()
    t = hunts.table(session.connection(), hunt)
    assert session.scalar(select(t.c.eth_min)) == 25   # travel's column for the place
    # The decision is kept, with every output and the configuration behind it.
    [judgement] = session.scalars(select(Judgement)).all()
    assert judgement.outputs["state"] == "passed" and judgement.outputs["eth_min"] == 25
    assert judgement.outputs["balcony"] is True   # a column per marker
    assert judgement.model and judgement.pipeline_version == done.pipeline_version
    session.close()
    assert done.distance_km is not None  # geocode: from the owner's home
    # No comparables yet, so confidence is capped however sure the model is.
    assert done.confidence == 0.6
    # The must-have became a marker, and the question is kept with its answer.
    assert done.filter_results["balcony"]["question"].startswith("Does it have a private balcony")
    [(_, extract), (_, judged)] = calls
    assert "- balcony (true or false): Does it have" in extract
    assert "Commute to ETH: 25 min" in judged and "Road noise: 55 dB(A)" in judged
    assert "Does it have a private balcony, terrace or loggia? yes" in judged
    # The judge values the flat without its price, so the price cannot anchor it.
    assert "Price: 2400 CHF" in extract and "2400" not in judged

    # Judgements go with their hunt; the shared listing stays (directive 2).
    session = get_session()
    session.delete(session.get(SearchItem, hunt))
    session.commit()
    assert session.scalars(select(Judgement)).all() == [] and session.get(Listing, lid)
    session.close()


def test_evaluation_fails_below_the_rank_or_on_a_failed_question(db, monkeypatch):
    from dealcourier.ai.prompts import seed_default_prompts

    seed_default_prompts()
    hunt = make_hunt(features=["balcony"], min_score=70)
    session = get_session()
    low = add_listing(session, hunt)
    no_balcony = add_listing(session, hunt, latitude=ZURICH[0] + 0.01)
    session.close()
    evaluate(monkeypatch, hunt, low, rating=30)   # rank: mean of location 80, home 75, overall 30
    calls = evaluate(monkeypatch, hunt, no_balcony, balcony=False)
    assert load_item(hunt, low).reject_reason == "rank 61.7 below 70"
    assert load_item(hunt, no_balcony).state == "failed"
    assert [c[0] for c in calls] == ["extract"]   # an explicit no is never judged


def test_a_must_have_the_listing_is_silent_on_passes(db, monkeypatch):
    from dealcourier.ai.prompts import seed_default_prompts

    seed_default_prompts()
    hunt = make_hunt(features=["balcony"], min_score=70)
    session = get_session()
    silent = add_listing(session, hunt)
    session.close()
    evaluate(monkeypatch, hunt, silent, balcony=None)
    assert load_item(hunt, silent).state == "passed"


def test_photos_answer_what_the_text_left_open(db, monkeypatch):
    from PIL import Image

    from dealcourier.ai.prompts import seed_default_prompts
    from dealcourier.config import get_config
    from dealcourier.realestate import images

    seed_default_prompts()
    monkeypatch.setattr(get_config(), "vision_model", "eyes")
    hunt = make_hunt(features=["balcony"], min_score=None)
    session = get_session()
    lid = add_listing(session, hunt, image_urls=["https://img/1.jpg"])
    session.close()
    monkeypatch.setattr(images, "load_gallery", lambda urls, count: [Image.new("RGB", (16, 16))])
    calls = conftest.fake_model(
        monkeypatch, extract={"is_relevant": True, "answers": {"balcony": {"value": None}}},
        photos={"answers": {"balcony": "yes", "condition": 4, "red_flags": ["mould"],
                            "staged_or_render": False}, "summary": "bright"},
        judge={"estimated_value": 2100, "confidence": 0.7, "ratings": {"overall": 66}})
    pipeline.run_now(hunt, lid)
    done = load_item(hunt, lid)
    assert done.state == "passed" and done.balcony is True and done.condition == 4
    assert done.filter_results["balcony"]["reason"] == "seen in the photos"
    assert done.image_analysis["red_flags"] == "mould" and done.image_analysis["images_analysed"] == 1
    assert done.image_hash   # the cover is fingerprinted for cross-source duplicates
    assert [c[0] for c in calls] == ["extract", "photos", "judge"]
    assert "- condition (a number): Overall state of repair" in calls[1][1]
    assert "1 photos: bright" in calls[2][1]


def test_goods_and_flats_differ_only_in_configuration(db, monkeypatch):
    """Done-criterion of v3 stage 7: a goods hunt can run every component a
    flat hunt runs, with markers and ratings of its own."""
    from dealcourier.ai.prompts import seed_default_prompts
    from dealcourier.realestate import images

    seed_default_prompts()
    flat = make_hunt()
    session = get_session()
    lamps = SearchItem(name="Lamps", config={
        "components": pipeline.config.components(session.get(SearchItem, flat)),
        "markers": [{"name": "brass", "type": "yes/no", "question": "Is it brass?", "require": True},
                    {"name": "era", "type": "choice", "question": "Decade?", "choices": ["1950s", "1960s"]}],
        "ratings": [{"name": "style", "question": "mid-century character"}]})
    session.add(lamps)
    session.commit()
    lid = conftest.add_listing(session, lamps.id, title="Brass lamp", price=80)
    hunt = lamps.id
    session.close()
    assert ([s.name for s in pipeline.context(get_session(), hunt).steps]
            == [s.name for s in pipeline.context(get_session(), flat).steps])
    monkeypatch.setattr(images, "load_gallery", lambda urls, count: [])
    calls = conftest.fake_model(
        monkeypatch, extract={"is_relevant": True, "answers": {"brass": {"value": True},
                                                               "era": {"value": "1960s"}}},
        judge={"estimated_value": 200, "confidence": 0.8, "ratings": {"style": 85, "overall": 80}})
    pipeline.run_now(hunt, lid)
    done = load_item(hunt, lid)
    assert done.state == "passed" and done.brass is True and done.era == "1960s"
    assert done.rating_style == 85 and done.value_factor == 2.5
    assert "- era (one of: 1950s, 1960s): Decade?" in calls[0][1]
    assert "- style: mid-century character" in calls[1][1]


def test_location_limit_rejects_before_the_model(db, monkeypatch):
    hunt = make_hunt(max_road_noise_db=50)
    session = get_session()
    lid = add_listing(session, hunt)
    session.close()

    evaluate(monkeypatch, hunt, lid, extract=False)
    done = load_item(hunt, lid)
    assert done.state == "rejected" and "Road noise 55 dB" in done.reject_reason


def test_duplicates_are_never_evaluated(db, monkeypatch):
    hunt = make_hunt()
    session = get_session()
    original = add_listing(session, hunt)
    cid = add_listing(session, hunt, platform="realadvisor")
    session.close()
    same_flat(cid, original)
    evaluate(monkeypatch, hunt, cid, extract=False)
    assert load_item(hunt, cid).reject_reason.startswith("duplicate of")


def test_a_hunt_without_places_runs_no_location_components(db, monkeypatch):
    """Which components run follows from the hunt's configuration: a goods
    hunt is never sent to the location services or the photos."""
    from dealcourier.realestate import images, location

    monkeypatch.setattr(location, "build_report", lambda *a, **k: pytest.fail("location looked up"))
    monkeypatch.setattr(images, "load_gallery", lambda *a: pytest.fail("photos fetched"))
    conftest.fake_model(monkeypatch, extract={"is_relevant": True}, judge={"estimated_value": 20})
    session = get_session()
    lamps = SearchItem(name="Lamps")
    session.add(lamps)
    session.commit()
    lid = conftest.add_listing(session, lamps.id, title="lamp", price=10)
    hunt = lamps.id
    session.close()
    pipeline.run_now(hunt, lid)
    assert [s.name for s in pipeline.context(get_session(), hunt).steps] == [
        "geocode", "rules", "ai_extract", "marker_rules", "ai_judge", "decide", "route"]


def test_components_run_in_dependency_order_then_cheapest_first(db):
    hunt = make_hunt()
    steps = [s.name for s in pipeline.context(get_session(), hunt).steps]
    assert steps == ["geocode", "rules", "comparables", "location_report", "travel",
                     "location_rules", "ai_extract", "marker_rules", "photo_markers", "ai_judge",
                     "decide", "route"]


# ─── API ───────────────────────────────────────────────────────────────────

@pytest.fixture()
def client(db):
    from dealcourier.web.routers import hunts, search_items

    app = FastAPI()
    for router in (hunts.router, search_items.router):
        app.include_router(router, prefix="/api")
    return TestClient(as_admin(app))


def test_a_hunts_items_are_its_own(client):
    session = get_session()
    lamps = SearchItem(name="Lamps")
    session.add(lamps)
    session.commit()
    lamps = lamps.id
    flat = make_hunt()
    add_listing(session, flat, passed_filters=True, score=80)
    conftest.add_listing(session, lamps, title="lamp", price=10, passed_filters=True)
    session.close()
    goods = client.get(f"/api/hunts/{lamps}/items").json()
    assert [r["title"] for r in goods["rows"]] == ["lamp"]
    homes = client.get(f"/api/hunts/{flat}/items").json()
    assert homes["total"] == 1 and homes["rows"][0]["currency"] == "CHF"
    # Its listing facts are columns to filter by; a goods hunt has none of them.
    assert {"rooms", "living_area_m2", "price"} <= {c["name"] for c in homes["columns"]}
    assert "rooms" not in {c["name"] for c in goods["columns"]}


def test_items_filter_by_any_column_and_detail_has_the_rest(client):
    hunt = make_hunt()
    session = get_session()
    near = add_listing(session, hunt, price=2000, passed_filters=True, distance_km=3.0,
                       geo_report={"commutes": [{"label": "ETH", "minutes": 20}]})
    add_listing(session, hunt, price=2100, passed_filters=True, distance_km=12.0, rooms=2.0)
    failed = add_listing(session, hunt, price=2050, passed_filters=False)
    session.close()
    same_flat(failed, near)

    ids = lambda q: [r["id"] for r in client.get(f"/api/hunts/{hunt}/items?{q}").json()["rows"]]
    assert ids("max.distance_km=5") == [near]
    assert ids("min.rooms=3") == [near]
    assert ids("max.price=2050&show=passed&show=failed") == [failed, near]
    assert ids("show=failed") == [failed]
    detail = client.get(f"/api/hunts/{hunt}/items/{near}").json()
    assert detail["row"]["geo_report"]["commutes"][0]["minutes"] == 20
    assert [a["id"] for a in detail["also"]] == [failed]
    points = client.get(f"/api/hunts/{hunt}/items?points=true").json()
    assert len(points["points"]) == 2 and points["areas"][0]["label"] == "Zürich"
    assert any(layer["type"] == "base" for layer in points["layers"])


def test_creating_a_home_hunt_normalises_it(client):
    created = client.post("/api/search-items", json={
        "name": "Home", "preset": "flat", "platforms": ["flatfox", "ricardo"],
        "property_criteria": {"categories": ["room", "castle"]},
    }).json()
    assert created["preset"] == "flat" and created["generators"] == ["areas"]
    assert created["platforms"] == ["flatfox"]  # ricardo does not sell flats
    assert created["property_criteria"]["categories"] == ["room"]
    # No area given: one around the home postcode, so the hunt searches something.
    assert len(created["property_criteria"]["areas"]) == 1


def test_goods_hunts_cannot_pick_property_sources(client):
    created = client.post("/api/search-items", json={"name": "Lamps", "platforms": ["flatfox"]}).json()
    assert created["preset"] == "item" and created["platforms"] == ["tutti"]
    assert created["property_criteria"] is None


# ─── Elsewhere ─────────────────────────────────────────────────────────────

def test_new_platforms_arrive_enabled_on_existing_installs(db):
    from dealcourier import settings

    # Saved before the real-estate sources existed: only the goods list.
    settings._set(settings.ENABLED_SHOPS_KEY, json.dumps(["tutti", "anibis"]))
    enabled = settings.get_enabled_shops()
    assert "ricardo" not in enabled  # switched off by the user, stays off
    assert {"flatfox", "immostreet", "realadvisor", "immobilier"} <= set(enabled)
    settings.set_enabled_shops(["tutti"])
    assert settings.get_enabled_shops() == ["tutti"]


def test_property_alert_line():
    from dealcourier.notifications.push import summary_line

    listing = v1_listing(price=2450, rooms=3.5, living_area_m2=78, rank=81, location="Zürich",
                      property_details={"offer_type": "rent"},
                      geo_report={"commutes": [{"label": "ETH", "minutes": 21}, {"label": "Gym", "minutes": 9}]})
    assert summary_line(listing) == "2'450 CHF/mo · 3.5 rooms · 78 m² · rank 81 · Gym 9 min · Zürich"


def test_provider_sends_images_as_content_parts(monkeypatch):
    from dealcourier.ai.providers.openai_compatible_provider import OpenAICompatibleProvider

    sent = {}

    class FakeClient:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, url, headers, json):
            sent.update(json)

            class R:
                def raise_for_status(self): pass
                def json(self): return {"choices": [{"message": {"content": "{}"}}]}
            return R()

    monkeypatch.setattr("httpx.Client", FakeClient)
    provider = OpenAICompatibleProvider(api_key="k", base_url="https://x.test/v1")
    provider.complete("sys", "Return JSON", "m", 10, images=["data:image/jpeg;base64,AA=="])
    content = sent["messages"][1]["content"]
    assert content[0] == {"type": "text", "text": "Return JSON"}
    assert content[1]["image_url"]["url"].startswith("data:image/jpeg")
    provider.complete("sys", "plain", "m", 10)
    assert sent["messages"][1]["content"] == "plain"


def test_image_pick_and_dhash():
    from PIL import Image

    from dealcourier.realestate import images

    urls = [f"u{i}" for i in range(20)]
    picked = images.pick(urls, 6)
    assert picked[0] == "u0" and len(picked) == 6 and len(set(picked)) == 6
    assert picked[-1] != "u5"  # spread through the gallery, not the first six
    gradient = Image.linear_gradient("L").convert("RGB")
    assert images.dhash(gradient) == images.dhash(gradient.resize((128, 128)))
    # Mirrored brightness flips every bit.
    assert images.dhash(gradient.rotate(90)) != images.dhash(gradient.rotate(-90))


# ─── Flatfox Priority (premium-only contact) ───────────────────────────────

def test_priority_period():
    from datetime import datetime, timezone
    from dealcourier.connectors.flatfox import priority_active

    now = datetime(2026, 10, 8, 12, tzinfo=timezone.utc)
    assert priority_active("2026-10-22T23:59:59+02:00", now) is True
    assert priority_active("2026-10-01T23:59:59+02:00", now) is False
    assert priority_active(None, now) is False
    assert priority_active("garbage", now) is False


def test_premium_only_pins_are_not_fetched(db, monkeypatch):
    source = Flatfox()
    pins = [
        {"pk": 1, "latitude": ZURICH[0], "longitude": ZURICH[1], "flatfox_priority_exclusive_until": "2999-01-01T00:00:00+01:00"},
        {"pk": 2, "latitude": ZURICH[0], "longitude": ZURICH[1], "flatfox_priority_exclusive_until": "2000-01-01T00:00:00+01:00"},
        {"pk": 3, "latitude": ZURICH[0], "longitude": ZURICH[1], "flatfox_priority_exclusive_until": None},
    ]
    asked = []
    monkeypatch.setattr(source, "_pins", lambda area, filters, cat: pins)
    monkeypatch.setattr(source, "_details", lambda pks: asked.extend(pks) or [])
    source.fetch(Query("area", {"label": "z", "lat": ZURICH[0], "lon": ZURICH[1], "radius_km": 2}))
    assert asked == [2, 3]


def test_premium_only_listing_is_rejected_then_released(db):
    from dealcourier.realestate import scrape
    from dealcourier.pipeline.rules import PRIORITY_REASON

    hunt = make_hunt()
    session = get_session()
    lid = add_listing(session, hunt, property_details={
        "offer_type": "rent", "category": "apartment", "priority_until": "2999-01-01T00:00:00+01:00"})
    pipeline.run_now(hunt, lid)
    assert load_item(hunt, lid).reject_reason.startswith(PRIORITY_REASON)
    assert scrape.release_priority(session) == []  # still premium-only

    shared = session.get(Listing, lid)
    shared.attributes = {**shared.attributes, "priority_until": "2000-01-01T00:00:00+01:00"}
    session.commit()
    assert scrape.release_priority(session) == [(hunt, lid)]
    assert load_item(hunt, lid).state == "new"
    session.close()


def test_flatfox_parse_keeps_priority_date(db):
    record = {**FLATFOX_RECORD, "flatfox_priority_exclusive_until": "2026-10-22T23:59:59+02:00"}
    assert Flatfox().parse(record).attributes["priority_until"] == "2026-10-22T23:59:59+02:00"
