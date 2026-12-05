"""Homegate / Comparis alert emails -> listings.

Fixtures are real alert emails (2026-10-08), with the recipient address and
unsubscribe tokens redacted. Nothing touches the network: geocoding and the
evaluation queue are stubbed, and IMAP is a fake server.
"""

from pathlib import Path

import pytest

from conftest import as_admin, fake_model, judge, load_item

from dealcourier.db.engine import get_session
from dealcourier.db.models import Listing, SearchItem
from dealcourier.connectors import Sighting
from dealcourier.connectors import mailbox
from dealcourier.connectors.base import parse_price
from dealcourier.connectors.mailbox import parse_address, parse_bytes, to_sighting
from dealcourier.realestate import mailalerts
from dealcourier.timeutil import utc_now
from test_connectors import FakeIMAP

MAIL = Path(__file__).parent / "fixtures" / "mail"


def load(name):
    return parse_bytes((MAIL / name).read_bytes())


def ingest(items):
    return mailalerts.ingest([to_sighting(i) for i in items])


# ─── Parsing ───────────────────────────────────────────────────────────────

def test_homegate_alert():
    items = load("homegate_2.eml")
    assert [i.listing_id for i in items] == ["4003537491", "4003537498"]
    first = items[0]
    assert (first.price, first.rooms, first.area_m2) == (1740, 1.5, 28.0)
    assert (first.street, first.postcode, first.place) == ("Nordstrasse 274", "8037", "Zürich")
    assert first.url == "https://www.homegate.ch/mieten/4003537491"
    assert first.alert_name == "all" and first.offer_type == "rent"
    # The email thumbnail transform is stripped to get the full-size photo.
    assert first.image.startswith("https://media2.homegate.ch/listings/v2/")
    assert "4003537491" in first.image and "t_mail_notification_thumb" not in first.image


def test_immoscout24_alert():
    """Same SMG template as Homegate, but the link is a click tracker: the id
    comes from the photo, which is the same id Homegate uses."""
    [item] = load("immoscout24_1.eml")
    assert item.source == "immoscout24" and item.listing_id == "4003543171"
    assert item.url == "https://www.immoscout24.ch/mieten/4003543171"
    assert (item.street, item.postcode, item.rooms, item.price) == ("Herrligstrasse", "8048", 3.0, 1800)
    assert item.image.startswith("https://cdn.immoscout24.ch/listings/v2/")
    assert item.alert_name == "Zürich"


def test_smg_ids_are_not_guessed_when_photos_and_cards_do_not_pair(monkeypatch):
    """A card without a photo would shift every later pairing by one, so then
    no tracked card gets a photo id at all."""
    monkeypatch.setattr(mailbox, "_SMG_IMG", __import__("re").compile("(?!)"))
    [item] = load("immoscout24_1.eml")
    assert item.listing_id.startswith("s") and item.image is None
    assert to_sighting(item).attributes["smg_id"] is None


def test_comparis_new_and_price_updates():
    items = load("comparis_20.eml")
    assert len(items) == 21  # 20 new + 1 price update, footer excluded
    updates = [i for i in items if i.price_update]
    assert len(updates) == 1 and updates[0].street == "Ueberlandstrasse 327"
    assert all(i.postcode for i in items)
    assert not any("success with your search" in i.title for i in items)
    # Only cards with a real photo get one; placeholders mean none.
    assert sum(1 for i in items if i.image) == 5
    by_street = {i.street: i for i in items if i.street}
    hortensien = by_street["Hortensienstrasse 9"]
    assert (hortensien.price, hortensien.rooms, hortensien.area_m2) == (1850, 3.0, None)


def test_comparis_price_only_email():
    [item] = load("comparis_price.eml")
    assert item.price_update and item.price == 690
    assert mailbox.category_of(item.title) == "other"  # a storage room


def test_comparis_identity_ignores_price():
    """A price update has to map onto the listing it updates."""
    a = mailbox.AlertListing("comparis", "", "Flat", "u", price=1800, street="A 1", postcode="8000", rooms=2)
    b = mailbox.AlertListing("comparis", "", "Flat", "u", price=1650, street="A 1", postcode="8000", rooms=2)
    assert mailbox.comparis_identity(a) == mailbox.comparis_identity(b)


@pytest.mark.parametrize("text, value", [
    ("CHF 1’740.–", 1740), ("CHF 1,845", 1845), ("CHF 2’450.00", 2450), ("CHF 690", 690), ("Preis auf Anfrage", None),
])
def test_prices(text, value):
    assert parse_price(text) == value


@pytest.mark.parametrize("text, parts", [
    ("Nordstrasse 274, 8037 Zürich", ("Nordstrasse 274", "8037", "Zürich")),
    ("Avenue de Cour 12 | 1007 Lausanne", ("Avenue de Cour 12", "1007", "Lausanne")),
    ("8121 Benglen", (None, "8121", "Benglen")),
])
def test_addresses(text, parts):
    assert parse_address(text) == parts


def test_mojibake_is_repaired():
    assert mailbox.fix_mojibake("GemÃ¼tliches WG-Zimmer") == "Gemütliches WG-Zimmer"
    assert mailbox.fix_mojibake("Gemütlich") == "Gemütlich"


# ─── Ingest ────────────────────────────────────────────────────────────────

ZURICH = {"label": "Zürich", "lat": 47.38, "lon": 8.535, "radius_km": 6}


@pytest.fixture()
def hunt(db, monkeypatch):
    from dealcourier import geo, pipeline

    monkeypatch.setattr(geo, "geocode", lambda text, country=None: None)  # postcode centroids only
    queued = []
    monkeypatch.setattr(pipeline, "submit", lambda ids: queued.extend(ids))
    from dealcourier.pipeline import presets

    _, flat = presets.preset("flat")
    balcony = {"name": "balcony", "type": "yes/no", "question": "Does it have a balcony?",
               "require": True, "sources": ["alert", "text", "photos"]}
    session = get_session()
    item = SearchItem(
        name="Flat", enabled=True, platforms=["flatfox", "comparis", "homegate", "immoscout24"],
        property_criteria={"offer_type": "rent", "categories": ["apartment"], "areas": [ZURICH],
                           "alert_guarantees": ["balcony", "not_ground_floor"]},
        config={**flat["config"], "markers": [balcony] + flat["config"]["markers"]},
        created_at=utc_now(), updated_at=utc_now())
    session.add(item)
    session.commit()
    hunt_id = item.id
    session.close()
    return hunt_id, queued


def stored(**where):
    """Shared listings by source (and source id), with their entity."""
    session = get_session()
    try:
        return session.query(Listing).filter_by(**where).order_by(Listing.id).all()
    finally:
        session.close()


def duplicate_of(listing):
    return listing.entity_id if listing.entity_id not in (None, listing.id) else None


def store(hunt_id, sighting):
    """A scraped (not emailed) sighting, through intake like the scheduler's."""
    from dealcourier import intake
    from dealcourier.connectors import Query

    session = get_session()
    try:
        return intake.ingest(session, intake.Batch([sighting], Query("text"), hunt_id,
                                                   source=sighting.source))[hunt_id]
    finally:
        session.close()


def test_ingest_assigns_by_area_and_applies_guarantees(hunt):
    hunt_id, queued = hunt
    result = ingest(load("homegate_2.eml"))
    # Nordstrasse (Zürich) is in the hunt's area; Kloten is 10 km out.
    matched = result.pop("matched")
    assert result == {"new": 1, "price_updates": 0, "skipped": 1}
    [listing] = stored(source="homegate")
    assert listing.source_id == "4003537491"
    assert matched == {hunt_id: [listing.id]}   # what the run's details list
    item = load_item(hunt_id, listing.id)
    assert item.guaranteed == ["balcony", "not_ground_floor"]
    assert item.smg_id == "4003537491"
    assert queued == [(hunt_id, listing.id)]


def test_sources_must_be_enabled_on_the_hunt(hunt):
    session = get_session()
    session.query(SearchItem).update({"platforms": ["flatfox"]})
    session.commit()
    session.close()
    assert ingest(load("homegate_2.eml"))["new"] == 0


def test_a_price_update_is_history_not_a_rejudgement(hunt):
    """D10: nothing is judged again by itself. The new price is stored, with
    the old one in the listing's versions and a price event."""
    from dealcourier.db.models import Event, ListingVersion

    hunt_id, queued = hunt
    items = load("comparis_20.eml")
    ingest(items)
    target = next(i for i in items if i.street == "Ueberlandstrasse 327")
    [listing] = stored(source="comparis", source_id=target.listing_id)
    judge(hunt_id, listing.id, True)

    target.price = 1750
    queued.clear()
    assert ingest([target])["price_updates"] == 1
    after = load_item(hunt_id, listing.id)
    assert after.price == 1750 and after.state == "passed" and queued == []
    assert after.price_history == [{"price": 1890, "until": after.price_history[0]["until"]}]
    session = get_session()
    [version] = session.query(ListingVersion).filter_by(listing_id=listing.id).all()
    assert version.changed["price"] == [1890, 1750]
    # The alert's stand-in text quotes the rent, so it changed too.
    events = [e.type for e in session.query(Event).filter_by(listing_id=listing.id)]
    assert events == ["new", "price", "text"]
    session.close()
    # The same price again is not an update.
    assert ingest([target])["price_updates"] == 0


def test_homegate_alert_defers_to_the_full_flatfox_copy(hunt):
    """Flatfox stores Homegate's id as smg_id: an exact match, and the richer
    record wins whichever arrived first."""
    hunt_id, _ = hunt
    [flatfox_id] = store(hunt_id, Sighting(
        "flatfox", "ff1", "u", "Full ad", price=1740, lat=47.39, lon=8.53, geo_precision="exact",
        attributes={"offer_type": "rent", "category": "apartment", "smg_id": "4003537491"}))

    ingest(load("homegate_2.eml"))
    [email_copy] = stored(source="homegate")
    assert duplicate_of(email_copy) == flatfox_id


def test_rich_listing_arriving_later_takes_over_from_the_email(hunt):
    hunt_id, _ = hunt
    ingest(load("homegate_2.eml"))
    raw = Sighting("flatfox", "ff2", "u", "Full ad", price=1740, lat=47.39, lon=8.53, geo_precision="exact",
                   attributes={"offer_type": "rent", "category": "apartment", "smg_id": "4003537491"})
    [flatfox_id] = store(hunt_id, raw)
    [email_copy] = stored(source="homegate")
    assert duplicate_of(email_copy) == flatfox_id
    assert duplicate_of(stored(source="flatfox")[0]) is None


def test_guaranteed_must_haves_are_not_asked_again(hunt, monkeypatch):
    """An alert email has no text to answer "balcony?" from, but the portal's
    filters guarantee it: the marker is answered without asking the model."""
    from dealcourier import pipeline
    from dealcourier.ai.prompts import seed_default_prompts
    from dealcourier.db import hunts
    from dealcourier.pipeline import ai

    seed_default_prompts()
    hunt_id, _ = hunt
    ingest(load("homegate_2.eml"))
    session = get_session()
    item = hunts.load(session, hunt_id, stored(source="homegate")[0].id)
    facts = ai.facts_text(item)
    assert "has a balcony" in facts and "not on the ground floor" in facts
    assert "imported from an alert email" in facts
    calls = fake_model(monkeypatch, extract={"is_relevant": True})
    ctx = pipeline.context(session, hunt_id)
    item = hunts.load(session, hunt_id, item.id)   # with the columns the context added
    ai.Extract().run(item, ctx)
    assert item.balcony is True and "- balcony (" not in calls[0][1]
    assert item.filter_results["balcony"]["reason"] == "guaranteed by the alert's filters"
    session.close()


# ─── Mailbox ───────────────────────────────────────────────────────────────

def test_poller_is_read_only_and_never_repeats(hunt, monkeypatch):
    from dealcourier.config import get_config

    cfg = get_config()
    monkeypatch.setattr(cfg, "mail_alert_user", "alerts@example.com")
    monkeypatch.setattr(cfg, "mail_alert_password", "secret")
    monkeypatch.setattr(mailbox.imaplib, "IMAP4_SSL", FakeIMAP)
    FakeIMAP.calls = []
    FakeIMAP.messages = {
        7: ("homegate.ch", (MAIL / "homegate_2.eml").read_bytes()),
        9: ("comparis.ch", (MAIL / "comparis_price.eml").read_bytes()),
    }

    first = mailalerts.poll()
    assert first["emails"] == 2 and first["new"] == 1
    assert ("select", "INBOX", True) in FakeIMAP.calls

    again = mailalerts.poll()
    assert again["emails"] == 0  # watermark: nothing is imported twice
    assert mailalerts.status()["last_error"] is None


def test_api_never_returns_the_password(db, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from dealcourier.web.routers import settings as settings_router

    app = FastAPI()
    app.include_router(settings_router.router, prefix="/api")
    client = TestClient(as_admin(app))
    res = client.put("/api/mail-alerts", json={"user": "alerts@example.com",
                                               "password": "abcd efgh ijkl mnop"}).json()
    assert res["configured"] is True and res["user"] == "alerts@example.com"
    assert "abcd" not in str(res) and "password" not in res
    from dealcourier.config import get_config

    assert get_config().mail_alert_password == "abcdefghijklmnop"  # spaces dropped
    assert client.put("/api/mail-alerts", json={"user": "nope"}).json().get("error")


def test_one_flat_from_homegate_immoscout24_and_flatfox_is_judged_once(hunt, monkeypatch):
    hunt_id, _ = hunt
    is24 = load("immoscout24_1.eml")
    hg = load("homegate_2.eml")[0]
    hg.listing_id = is24[0].listing_id  # the same flat reported by both portals
    hg.street, hg.postcode, hg.place = is24[0].street, is24[0].postcode, is24[0].place
    ingest(is24)
    ingest([hg])
    [first] = stored(source="immoscout24")
    [second] = stored(source="homegate")
    assert duplicate_of(first) is None and duplicate_of(second) == first.id

    # The full Flatfox copy arrives last and still wins.
    raw = Sighting("flatfox", "ff9", "u", "Full ad", price=1800, lat=47.39, lon=8.53, geo_precision="exact",
                   attributes={"offer_type": "rent", "category": "apartment", "smg_id": first.source_id})
    [flatfox_id] = store(hunt_id, raw)
    assert duplicate_of(stored(source="immoscout24")[0]) == flatfox_id
    assert duplicate_of(stored(source="homegate")[0]) == flatfox_id
    assert duplicate_of(stored(source="flatfox")[0]) is None


def test_immostreet_links_and_supersedes_alert_emails(hunt):
    hunt_id, _ = hunt
    session = get_session()
    session.query(SearchItem).update({"platforms": ["immostreet", "homegate", "immoscout24"]})
    session.commit()
    session.close()

    ingest(load("homegate_2.eml"))
    hg_id = stored(source="homegate")[0].source_id
    is_sighting = Sighting(
        "immostreet", hg_id, f"https://www.homegate.ch/mieten/{hg_id}", "Full ImmoStreet ad",
        text="Helle Wohnung mit Balkon", price=1740, lat=47.39, lon=8.53, geo_precision="exact",
        attributes={"offer_type": "rent", "category": "apartment", "smg_id": hg_id},
    )
    [immo_id] = store(hunt_id, is_sighting)
    assert duplicate_of(stored(source="homegate")[0]) == immo_id
    assert duplicate_of(stored(source="immostreet")[0]) is None
