"""Property hunts: source parsing, criteria, comparables, dedupe, evaluation, API.

The fixtures mirror the real responses captured while researching the sources
(docs/real-estate-spec.md), trimmed to the fields the code reads. Nothing here
touches the network: geo lookups, image downloads and the model are stubbed.
"""

import base64
import json
from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dealcourier.db.engine import get_session
from dealcourier.db.models import Listing, SearchItem
from dealcourier.realestate import criteria as crit_mod
from dealcourier.realestate import dedupe, market, scrape
from dealcourier.realestate.criteria import Anchor, Area, Criteria, location_limits, prefilter
from dealcourier.realestate.sources.base import parse_area, parse_rent, parse_rooms
from dealcourier.realestate.sources.flatfox import FlatfoxSource, bbox, category_of
from dealcourier.realestate.sources.realadvisor import (
    RealAdvisorSource,
    area_slug,
    card_urls,
    extract_listings,
    rsc_blob,
    slug_candidates,
    slugify,
)
from dealcourier.realestate.sources.tutti import TuttiPropertySource, classify
from dealcourier.scrapers.base import RawListing
from dealcourier.timeutil import utc_now

ZURICH = (47.3769, 8.5417)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Every geo service answers "no data" unless a test says otherwise."""
    from dealcourier.realestate import geo

    monkeypatch.setattr(geo, "geocode", lambda text: None)
    monkeypatch.setattr(geo, "oev_class", lambda lat, lon: {"checked": True, "class": "B"})
    monkeypatch.setattr(geo, "noise_db", lambda lat, lon, layer: 55.0 if "strassen" in layer else 30.0)
    monkeypatch.setattr(geo, "building", lambda lat, lon: {"year_built": 1965, "heating": "gas"})
    monkeypatch.setattr(geo, "nearest_stops", lambda lat, lon, limit=3: [
        {"id": "1", "name": "Stop", "distance_m": 120}])
    monkeypatch.setattr(geo, "amenities", lambda lat, lon, url: None)
    monkeypatch.setattr(geo, "commute", lambda lat, lon, anchor: {
        "label": anchor.label, "minutes": 25, "max_minutes": anchor.max_minutes,
        "transfers": 1, "mode": "transit", "anchor": [anchor.lat, anchor.lon]})


def make_hunt(**criteria) -> int:
    base = {"offer_type": "rent", "categories": ["apartment"],
            "areas": [{"label": "Zürich", "lat": ZURICH[0], "lon": ZURICH[1], "radius_km": 5}]}
    base.update(criteria)
    session = get_session()
    try:
        item = SearchItem(name="Flat", kind="property", property_criteria=base,
                          platforms=["flatfox"], created_at=utc_now(), updated_at=utc_now())
        session.add(item)
        session.commit()
        return item.id
    finally:
        session.close()


def add_listing(session, **kw) -> Listing:
    n = session.query(Listing).count()
    defaults = dict(
        platform="flatfox", platform_id=f"p{n}", title="Flat", price=2000,
        url="https://x.test", latitude=ZURICH[0], longitude=ZURICH[1],
        geo_precision="exact", rooms=3.5, living_area_m2=80.0,
        property_details={"offer_type": "rent", "category": "apartment"},
        scraped_at=utc_now(),
    )
    listing = Listing(**{**defaults, **kw})
    session.add(listing)
    session.flush()
    return listing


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
    assert parse_rent(text) == value


# ─── Criteria ──────────────────────────────────────────────────────────────

def test_criteria_drop_junk_and_clamp():
    c = Criteria.from_dict({
        "offer_type": "lease", "categories": ["castle", "room"],
        "areas": [{"label": "x", "lat": "47.1", "lon": 8.2, "radius_km": 500}, {"lat": None}],
        "features": ["balcony", "moat"], "min_oev_class": "b", "price_max": "2800",
    })
    assert c.offer_type == "rent"
    assert c.categories == ["room"]
    assert len(c.areas) == 1 and c.areas[0].radius_km == 60.0
    assert c.features == ["balcony"]
    assert c.min_oev_class == "B"
    assert c.price_max == 2800


def test_prefilter_unknown_size_passes_known_size_is_checked(db):
    c = Criteria.from_dict({"rooms_min": 3, "price_max": 2500,
                            "areas": [{"label": "z", "lat": ZURICH[0], "lon": ZURICH[1], "radius_km": 2}]})
    unknown = Listing(price=2000, rooms=None, living_area_m2=None, latitude=ZURICH[0],
                      longitude=ZURICH[1], property_details={"offer_type": "rent", "category": "apartment"})
    assert prefilter(unknown, c) == (True, None)
    small = Listing(price=2000, rooms=2.0, property_details={"offer_type": "rent"})
    assert prefilter(small, c)[0] is False
    far = Listing(price=2000, latitude=47.5, longitude=8.72, property_details={})
    assert prefilter(far, c) == (False, "outside every search area")
    temp = Listing(price=2000, property_details={"is_temporary": True})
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
    c = Criteria.from_dict({"exclude_temporary": True})
    listing = Listing(title=title, description="", price=1800, property_details={"offer_type": "rent"})
    assert (prefilter(listing, c) == (False, "temporary / sublet")) is temporary


@pytest.mark.parametrize("title, shared", [
    ("Two rooms for rent in shared apartment", True),
    ("WG-Zimmer zu vermieten in heller Altbauwohnung", True),
    ("Zimmer in WG an zentraler Lage", True),
    ("Grosszügige 2-Zimmer Wohnung in Oerlikon", False),
])
def test_wg_rooms_filed_as_flats_are_kept_out_of_flat_hunts(db, title, shared):
    flats = Criteria.from_dict({"categories": ["apartment"], "exclude_temporary": False})
    listing = Listing(title=title, description="", price=1200,
                      property_details={"offer_type": "rent", "category": "apartment"})
    assert (prefilter(listing, flats) == (False, "room in a shared flat")) is shared
    # A hunt that wants rooms keeps them.
    rooms = Criteria.from_dict({"categories": ["apartment", "room"], "exclude_temporary": False})
    assert prefilter(listing, rooms)[0] is True


def test_location_limits_unknowns_pass():
    c = Criteria(max_road_noise_db=58, min_oev_class="B",
                 anchors=[Anchor(label="ETH", lat=0, lon=0, max_minutes=30)])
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
    listing = FlatfoxSource().parse(FLATFOX_RECORD)
    assert listing.price == 1980 and listing.rooms == 1.5 and listing.living_area_m2 == 34
    assert listing.geo_precision == "exact"
    assert listing.url == "https://flatfox.ch/de/wohnung/neustadt-68-8200-schaffhausen/86390299/"
    # Relative image paths must not resolve against the dashboard's origin.
    assert listing.image_url == "https://flatfox.ch/thumb/ff/a.jpg"
    assert listing.image_urls == ["https://cdn.flatfox.ch/a.jpg", "https://flatfox.ch/thumb/ff/b.jpg"]
    d = listing.property_details
    assert d["features"] == ["balcony", "parking", "view"]
    assert d["rent_net"] == 1730 and d["available_from"] == "2026-12-01"
    assert d["smg_id"] == "4003497889"


def test_flatfox_category_and_bbox():
    assert category_of("SHARED", "SHARED_FLAT") == "room"
    assert category_of("APARTMENT", "SINGLE_ROOM") == "room"
    assert category_of("HOUSE", "CHALET") == "house"
    box = bbox(Area(label="z", lat=47.0, lon=8.0, radius_km=11.1))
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
    [listing] = RealAdvisorSource().parse_page(page, "rent", "apartment", "https://realadvisor.ch/s")
    assert listing.url.endswith("191-binzmuhlestrasse-8050-zurich-OOG4-4XPB")
    assert listing.price == 2800 and listing.rooms == 3.5 and listing.living_area_m2 == 97
    # The "$72" reference resolves, with its byte length counted in UTF-8.
    assert "Hell\nund ruhig — Zürich" in listing.description
    assert listing.description.startswith("• Moderne Küche")
    assert listing.image_urls[0].startswith("https://img.realadvisor.ch/_/rs:fill:1280:720")
    assert listing.property_details["url_is_search_page"] is False


def test_realadvisor_falls_back_to_search_page_without_a_card(db):
    page = realadvisor_page(RA_RECORD, "x", None)
    [listing] = RealAdvisorSource().parse_page(page, "rent", "apartment", "https://realadvisor.ch/s")
    assert listing.url == "https://realadvisor.ch/s"
    assert listing.property_details["url_is_search_page"] is True


def test_realadvisor_slugs():
    assert slugify("Küsnacht ZH") == "kusnacht-zh"
    assert area_slug(Area(label="x", lat=0, lon=0, realadvisor_slug="/kanton-zug/")) == "kanton-zug"
    # Cities, then the nearest postcode, then the municipality's main postcode
    # (8401 is a secondary Winterthur code; RealAdvisor only knows 8400).
    candidates = slug_candidates(Area(label="Winterthur", lat=47.4990, lon=8.7202))
    assert candidates[0] == "stadt-winterthur"
    assert "8400-winterthur" in candidates
    assert area_slug(Area(label="x", lat=47.4990, lon=8.7202)) == "stadt-winterthur"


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
    listing = TuttiPropertySource().parse(TUTTI_NODE)
    assert listing.price == 1890  # "pro Monat" no longer drops the listing
    assert listing.rooms == 2.5 and listing.living_area_m2 == 60.0
    assert listing.url == "https://www.tutti.ch/de/vi/83358360"
    d = listing.property_details
    assert d["is_temporary"] and d["is_furnished"] and d["offer_type"] == "rent"
    assert listing.latitude is None  # located at store time


def test_tutti_skips_other_categories(db):
    assert TuttiPropertySource().parse({**TUTTI_NODE, "primaryCategory": {"categoryID": "moving"}}) is None


def test_tutti_studio_is_one_room_even_if_the_body_mentions_others(db):
    node = {**TUTTI_NODE, "localization": {"title": "Gemütliches Studio-Apartment",
                                           "body": "Wir bieten auch 10 x 2 Zimmer Wohnungen an."}}
    assert TuttiPropertySource().parse(node).rooms == 1.0


def test_classify():
    assert classify("Schönes WG-Zimmer frei", 800) == ("rent", "room")
    assert classify("Einfamilienhaus zu verkaufen", 1_200_000) == ("buy", "house")
    assert classify("3.5 Zimmer Wohnung", 2100) == ("rent", "apartment")


# ─── Storing, locating, dedupe ─────────────────────────────────────────────

def raw(platform, pid, **kw):
    defaults = dict(platform=platform, platform_id=pid, title="Flat", price=2000, url="u",
                    latitude=ZURICH[0], longitude=ZURICH[1], geo_precision="exact", rooms=3.5,
                    property_details={"offer_type": "rent", "category": "apartment"})
    return RawListing(**{**defaults, **kw})


def test_store_links_a_cross_source_copy(db):
    hunt = make_hunt()
    session = get_session()
    seen = set()
    [first] = scrape.store(session, hunt, [raw("flatfox", "1")], seen)
    # 10 m away, same rooms, price within 3%: the same flat on another portal.
    [second] = scrape.store(session, hunt, [raw("realadvisor", "9", latitude=ZURICH[0] + 0.00009,
                                                 price=2040)], seen)
    # Different room count: a neighbour, not a copy.
    [third] = scrape.store(session, hunt, [raw("tutti", "5", rooms=2.5)], seen)
    assert session.get(Listing, second).duplicate_of_id == first
    assert session.get(Listing, third).duplicate_of_id is None
    assert session.get(Listing, first).distance_km is not None
    session.close()


def test_locate_falls_back_to_postcode(db):
    listing = Listing(title="Wohnung", description="", postcode="8050", location="Zürich")
    scrape.locate(listing)
    assert listing.geo_precision == "postcode" and listing.latitude is not None


def test_locate_uses_a_street_address_near_the_postcode(db, monkeypatch):
    from dealcourier.realestate import geo

    monkeypatch.setattr(geo, "geocode", lambda text: {
        "lat": 47.4131, "lon": 8.5320, "origin": "address", "label": "Binzmühlestrasse 191 8050 Zürich"})
    listing = Listing(title="Wohnung", description="An der Binzmühlestrasse 191 vermieten wir",
                      postcode="8050", location="Zürich", property_details={})
    scrape.locate(listing)
    assert listing.geo_precision == "address"
    assert listing.property_details["address"].startswith("Binzmühlestrasse")


def test_image_duplicate_needs_a_similar_price(db):
    session = get_session()
    original = add_listing(session, platform="flatfox", image_hash="ffff0000ffff0000", price=2000)
    copy = add_listing(session, platform="realadvisor", image_hash="ffff0000ffff0001", price=2050)
    other = add_listing(session, platform="tutti", image_hash="ffff0000ffff0000", price=3400)
    assert dedupe.find_image_duplicate(session, copy) == original.id
    # Same agency cover photo, different flat.
    assert dedupe.find_image_duplicate(session, other) is None
    session.close()


# ─── Comparables ───────────────────────────────────────────────────────────

def test_comparables_median_and_position(db):
    session = get_session()
    for i, per_m2 in enumerate([25, 28, 30, 32, 34, 36, 38, 40, 45]):
        add_listing(session, price=per_m2 * 80, latitude=ZURICH[0] + i * 0.001)
    # Too old, wrong offer type and a parking spot must all be ignored.
    add_listing(session, price=400, scraped_at=utc_now() - timedelta(days=400))
    add_listing(session, price=900_000, property_details={"offer_type": "buy", "category": "apartment"})
    add_listing(session, price=150, living_area_m2=12)
    target = add_listing(session, price=2400, latitude=ZURICH[0] + 0.0005)
    result = market.comparables(session, target)
    assert result["n"] == 9 and result["radius_km"] == 1.5
    assert result["median_per_m2"] == 34.0
    assert result["expected_price"] == 2720
    assert result["own_per_m2"] == 30.0 and result["percentile"] == pytest.approx(2 / 9, abs=0.01)
    session.close()


def test_comparables_without_coordinates():
    assert market.comparables(None, Listing(price=1, property_details={"offer_type": "rent"})) == {
        "n": 0, "note": "no coordinates"}


# ─── Evaluation ────────────────────────────────────────────────────────────

def fake_model(score=78, value=2600, passed=True):
    def answer(system, user_content, **kw):
        answer.prompt = user_content
        return {"is_relevant": True, "relevance_reason": "flat", "estimated_value": value,
                "confidence": 0.9, "score": score, "pros": ["quiet"], "cons": [],
                "extracted": {"living_area_m2": 70, "floor": 3}, "reasoning": "ok",
                "filters": {"filter_1": {"passed": passed, "reason": "balcony in photo"}}}
    return answer


def evaluate(monkeypatch, listing_id, model):
    from dealcourier.realestate import evaluator, images

    monkeypatch.setattr(evaluator, "single_message", model)
    monkeypatch.setattr(images, "load_gallery", lambda urls, count: [])
    return evaluator.evaluate_property_listing(listing_id)


def test_evaluation_passes_and_records_everything(db, monkeypatch):
    from dealcourier.ai.prompts import seed_default_prompts

    seed_default_prompts()
    hunt = make_hunt(features=["balcony"], min_score=70,
                     anchors=[{"label": "ETH", "lat": 47.3763, "lon": 8.5477, "max_minutes": 30}])
    session = get_session()
    listing = add_listing(session, search_item_id=hunt, living_area_m2=None, price=2400)
    session.commit()
    lid = listing.id
    session.close()

    model = fake_model()
    assert evaluate(monkeypatch, lid, model) is True
    session = get_session()
    done = session.get(Listing, lid)
    assert done.passed_filters is True and done.score == 78
    assert done.value_factor == round(2600 / 2400, 2)
    assert done.living_area_m2 == 70  # filled from the model's extraction
    assert done.geo_report["commutes"][0]["minutes"] == 25
    # No comparables yet, so confidence is capped however sure the model is.
    assert done.confidence == 0.6
    # The must-have became a question, and the question is kept with its answer.
    assert done.filter_results["filter_1"]["question"].startswith("Does it have a private balcony")
    assert "Commute to ETH: 25 min" in model.prompt
    assert "Road noise: 55 dB(A)" in model.prompt
    session.close()


def test_evaluation_fails_below_score_or_on_a_failed_question(db, monkeypatch):
    from dealcourier.ai.prompts import seed_default_prompts

    seed_default_prompts()
    hunt = make_hunt(features=["balcony"], min_score=70)
    session = get_session()
    low = add_listing(session, search_item_id=hunt).id
    no_balcony = add_listing(session, search_item_id=hunt, latitude=ZURICH[0] + 0.01).id
    session.commit()
    session.close()
    evaluate(monkeypatch, low, fake_model(score=60))
    evaluate(monkeypatch, no_balcony, fake_model(passed=False))
    session = get_session()
    assert session.get(Listing, low).passed_filters is False
    assert session.get(Listing, no_balcony).passed_filters is False
    session.close()


def test_location_limit_rejects_before_the_model(db, monkeypatch):
    hunt = make_hunt(max_road_noise_db=50)
    session = get_session()
    lid = add_listing(session, search_item_id=hunt).id
    session.commit()
    session.close()

    def never(*a, **k):
        raise AssertionError("the model must not be called")

    evaluate(monkeypatch, lid, never)
    session = get_session()
    done = session.get(Listing, lid)
    assert done.passed_filters is False and "road noise 55 dB" in done.eval_reasoning
    session.close()


def test_duplicates_are_never_evaluated(db, monkeypatch):
    hunt = make_hunt()
    session = get_session()
    original = add_listing(session, search_item_id=hunt)
    copy = add_listing(session, search_item_id=hunt, duplicate_of_id=original.id)
    session.commit()
    cid = copy.id
    session.close()
    evaluate(monkeypatch, cid, lambda *a, **k: pytest.fail("model called for a duplicate"))
    session = get_session()
    assert session.get(Listing, cid).eval_reasoning.startswith("Prefiltered: duplicate of")
    session.close()


def test_goods_listings_still_take_the_goods_path(db, monkeypatch):
    """The dispatch keys on property_details; a goods listing must never be
    routed to the property evaluator."""
    from dealcourier.ai import evaluator as goods
    from dealcourier.realestate import evaluator as homes

    monkeypatch.setattr(homes, "evaluate_property_listing", lambda i: pytest.fail("wrong path"))
    session = get_session()
    listing = Listing(platform="tutti", platform_id="g1", title="lamp", price=10, url="u")
    session.add(listing)
    session.commit()
    lid = listing.id
    session.close()
    monkeypatch.setattr(goods, "single_message", lambda **k: None)
    goods.evaluate_listing_single(lid)


# ─── API ───────────────────────────────────────────────────────────────────

@pytest.fixture()
def client(db):
    from dealcourier.web.routers import dashboard, properties, search_items

    app = FastAPI()
    for router in (dashboard.router, properties.router, search_items.router):
        app.include_router(router, prefix="/api")
    return TestClient(app)


def test_homes_and_deals_are_kept_apart(client):
    session = get_session()
    add_listing(session, passed_filters=True, evaluated=True, score=80)
    session.add(Listing(platform="tutti", platform_id="g", title="lamp", price=10, url="u"))
    session.commit()
    session.close()
    goods = client.get("/api/listings?kind=goods").json()
    assert [l["title"] for l in goods["listings"]] == ["lamp"]
    homes = client.get("/api/properties").json()
    assert homes["total"] == 1 and homes["listings"][0]["kind"] == "property"


def test_property_filters_and_detail(client):
    session = get_session()
    near = add_listing(session, price=2000, geo_report={"commutes": [{"label": "ETH", "minutes": 20}],
                                                        "road_noise_db": 52})
    add_listing(session, price=2100, geo_report={"commutes": [{"label": "ETH", "minutes": 45}]})
    add_listing(session, price=2050, duplicate_of_id=near.id)
    session.commit()
    near_id = near.id
    session.close()

    quick = client.get("/api/properties?max_commute=30").json()
    assert [l["id"] for l in quick["listings"]] == [near_id]
    assert client.get("/api/properties?include_duplicates=true").json()["total"] == 3
    detail = client.get(f"/api/properties/{near_id}").json()
    assert detail["best_commute"]["minutes"] == 20
    assert [c["platform"] for c in detail["also_listed"]] == ["flatfox"]
    points = client.get("/api/properties/map").json()["points"]
    assert len(points) == 2


def test_creating_a_home_hunt_normalises_it(client):
    created = client.post("/api/search-items", json={
        "name": "Home", "kind": "property", "platforms": ["flatfox", "ricardo"],
        "property_criteria": {"categories": ["room", "castle"]},
    }).json()
    assert created["kind"] == "property"
    assert created["platforms"] == ["flatfox"]  # ricardo does not sell flats
    assert created["property_criteria"]["categories"] == ["room"]
    # No area given: one around the home postcode, so the hunt searches something.
    assert len(created["property_criteria"]["areas"]) == 1


def test_goods_hunts_cannot_pick_property_sources(client):
    created = client.post("/api/search-items", json={"name": "Lamps", "platforms": ["flatfox"]}).json()
    assert created["kind"] == "goods" and created["platforms"] == ["tutti"]
    assert created["property_criteria"] is None


# ─── Elsewhere ─────────────────────────────────────────────────────────────

def test_new_platforms_arrive_enabled_on_existing_installs(db):
    from dealcourier import settings

    # Saved before the real-estate sources existed: only the goods list.
    settings._set(settings.ENABLED_SHOPS_KEY, json.dumps(["tutti", "anibis"]))
    enabled = settings.get_enabled_shops()
    assert "ricardo" not in enabled  # switched off by the user, stays off
    assert "flatfox" in enabled and "realadvisor" in enabled
    settings.set_enabled_shops(["tutti"])
    assert settings.get_enabled_shops() == ["tutti"]


def test_property_alert_line():
    from dealcourier.notifications.discord import _summary_line

    listing = Listing(price=2450, rooms=3.5, living_area_m2=78, score=81, location="Zürich",
                      property_details={"offer_type": "rent"},
                      geo_report={"commutes": [{"label": "ETH", "minutes": 21}, {"label": "Gym", "minutes": 9}]})
    assert _summary_line(listing) == "**2'450 CHF/mo**  ·  3.5 rooms  ·  78 m²  ·  score 81  ·  Gym 9 min  ·  Zürich"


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
    from dealcourier.realestate.sources.flatfox import priority_active

    now = datetime(2026, 10, 8, 12, tzinfo=timezone.utc)
    assert priority_active("2026-10-22T23:59:59+02:00", now) is True
    assert priority_active("2026-10-01T23:59:59+02:00", now) is False
    assert priority_active(None, now) is False
    assert priority_active("garbage", now) is False


def test_premium_only_pins_are_not_fetched(db, monkeypatch):
    source = FlatfoxSource()
    pins = [
        {"pk": 1, "latitude": ZURICH[0], "longitude": ZURICH[1], "flatfox_priority_exclusive_until": "2999-01-01T00:00:00+01:00"},
        {"pk": 2, "latitude": ZURICH[0], "longitude": ZURICH[1], "flatfox_priority_exclusive_until": "2000-01-01T00:00:00+01:00"},
        {"pk": 3, "latitude": ZURICH[0], "longitude": ZURICH[1], "flatfox_priority_exclusive_until": None},
    ]
    asked = []
    monkeypatch.setattr(source, "_pins", lambda area, criteria, cat: pins)
    monkeypatch.setattr(source, "_details", lambda pks: asked.extend(pks) or [])
    seen = set()
    source.search_area(Area(label="z", lat=ZURICH[0], lon=ZURICH[1], radius_km=2), Criteria(), seen)
    assert asked == [2, 3]
    assert "1" not in seen  # so it looks new once the period ends


def test_premium_only_listing_is_rejected_then_released(db):
    from dealcourier.realestate import scrape
    from dealcourier.realestate.criteria import PRIORITY_REASON

    hunt = make_hunt()
    session = get_session()
    listing = add_listing(session, search_item_id=hunt, property_details={
        "offer_type": "rent", "category": "apartment", "priority_until": "2999-01-01T00:00:00+01:00"})
    ok, reason = prefilter(listing, Criteria.from_item(session.get(SearchItem, hunt)))
    assert ok is False and reason.startswith(PRIORITY_REASON)

    listing.evaluated, listing.passed_filters = True, False
    listing.eval_reasoning = f"Prefiltered: {reason}"
    session.commit()
    assert scrape.release_priority(session) == []  # still premium-only

    details = dict(listing.property_details)
    details["priority_until"] = "2000-01-01T00:00:00+01:00"
    listing.property_details = details
    session.commit()
    assert scrape.release_priority(session) == [listing.id]
    assert session.get(Listing, listing.id).evaluated is False
    session.close()


def test_flatfox_parse_keeps_priority_date(db):
    record = {**FLATFOX_RECORD, "flatfox_priority_exclusive_until": "2026-10-22T23:59:59+02:00"}
    assert FlatfoxSource().parse(record).property_details["priority_until"] == "2026-10-22T23:59:59+02:00"
