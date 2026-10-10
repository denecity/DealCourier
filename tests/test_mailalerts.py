"""Homegate / Comparis alert emails -> listings.

Fixtures are real alert emails (2026-10-08), with the recipient address and
unsubscribe tokens redacted. Nothing touches the network: geocoding and the
evaluation queue are stubbed, and IMAP is a fake server.
"""

from pathlib import Path

import pytest

from dealcourier.db.engine import get_session
from dealcourier.db.models import Listing, SearchItem
from dealcourier.realestate import mailalerts
from dealcourier.realestate.mailalerts import parse_bytes, parse_price, parse_address
from dealcourier.timeutil import utc_now

MAIL = Path(__file__).parent / "fixtures" / "mail"


def load(name):
    return parse_bytes((MAIL / name).read_bytes())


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
    monkeypatch.setattr(mailalerts, "_SMG_IMG", __import__("re").compile("(?!)"))
    [item] = load("immoscout24_1.eml")
    assert item.listing_id.startswith("s") and item.image is None
    raw = mailalerts.to_raw(item)
    assert raw.property_details["smg_id"] is None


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
    assert mailalerts.category_of(item.title) == "other"  # a storage room


def test_comparis_identity_ignores_price():
    """A price update has to map onto the listing it updates."""
    a = mailalerts.AlertListing("comparis", "", "Flat", "u", price=1800, street="A 1", postcode="8000", rooms=2)
    b = mailalerts.AlertListing("comparis", "", "Flat", "u", price=1650, street="A 1", postcode="8000", rooms=2)
    assert mailalerts.comparis_identity(a) == mailalerts.comparis_identity(b)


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
    assert mailalerts.fix_mojibake("GemÃ¼tliches WG-Zimmer") == "Gemütliches WG-Zimmer"
    assert mailalerts.fix_mojibake("Gemütlich") == "Gemütlich"


# ─── Ingest ────────────────────────────────────────────────────────────────

ZURICH = {"label": "Zürich", "lat": 47.38, "lon": 8.535, "radius_km": 6}


@pytest.fixture()
def hunt(db, monkeypatch):
    from dealcourier.realestate import geo
    from dealcourier.scheduler import eval_queue

    monkeypatch.setattr(geo, "geocode", lambda text: None)  # postcode centroids only
    queued = []
    monkeypatch.setattr(eval_queue, "submit", lambda ids: queued.extend(ids))
    session = get_session()
    item = SearchItem(
        name="Flat", kind="property", enabled=True, platforms=["flatfox", "comparis", "homegate", "immoscout24"],
        property_criteria={"offer_type": "rent", "categories": ["apartment"], "areas": [ZURICH],
                           "features": ["balcony"], "alert_guarantees": ["balcony", "not_ground_floor"]},
        created_at=utc_now(), updated_at=utc_now())
    session.add(item)
    session.commit()
    hunt_id = item.id
    session.close()
    return hunt_id, queued


def stored(**where):
    session = get_session()
    try:
        return session.query(Listing).filter_by(**where).all()
    finally:
        session.close()


def test_ingest_assigns_by_area_and_applies_guarantees(hunt):
    hunt_id, queued = hunt
    result = mailalerts.ingest(load("homegate_2.eml"))
    # Nordstrasse (Zürich) is in the hunt's area; Kloten is 10 km out.
    assert result == {"new": 1, "price_updates": 0, "skipped": 1}
    [listing] = stored(platform="homegate")
    assert listing.search_item_id == hunt_id and listing.platform_id == "4003537491"
    assert listing.property_details["guaranteed"] == ["balcony", "not_ground_floor"]
    assert listing.property_details["smg_id"] == "4003537491"
    assert queued == [listing.id]


def test_sources_must_be_enabled_on_the_hunt(hunt):
    session = get_session()
    session.query(SearchItem).update({"platforms": ["flatfox"]})
    session.commit()
    session.close()
    assert mailalerts.ingest(load("homegate_2.eml"))["new"] == 0


def test_price_update_rejudges_without_realerting(hunt):
    _, queued = hunt
    items = load("comparis_20.eml")
    mailalerts.ingest(items)
    target = next(i for i in items if i.street == "Ueberlandstrasse 327")
    [listing] = stored(platform="comparis", platform_id=target.listing_id)
    session = get_session()
    row = session.get(Listing, listing.id)
    row.evaluated, row.passed_filters, row.notified = True, True, True
    session.commit()
    session.close()

    target.price = 1750
    queued.clear()
    assert mailalerts.ingest([target])["price_updates"] == 1
    [after] = stored(platform="comparis", platform_id=target.listing_id)
    assert after.price == 1750 and after.evaluated is False and after.notified is True
    assert after.property_details["price_history"][0]["price"] == 1890
    assert queued == [after.id]
    # The same price again is not an update.
    assert mailalerts.ingest([target])["price_updates"] == 0


def test_homegate_alert_defers_to_the_full_flatfox_copy(hunt):
    """Flatfox stores Homegate's id as smg_id: an exact match, and the richer
    record wins whichever arrived first."""
    hunt_id, _ = hunt
    session = get_session()
    flatfox = Listing(platform="flatfox", platform_id="ff1", search_item_id=hunt_id, title="Full ad",
                      price=1740, url="u", latitude=47.39, longitude=8.53, geo_precision="exact",
                      property_details={"offer_type": "rent", "category": "apartment", "smg_id": "4003537491"},
                      scraped_at=utc_now())
    session.add(flatfox)
    session.commit()
    flatfox_id = flatfox.id
    session.close()

    mailalerts.ingest(load("homegate_2.eml"))
    [email_copy] = stored(platform="homegate")
    assert email_copy.duplicate_of_id == flatfox_id


def test_rich_listing_arriving_later_takes_over_from_the_email(hunt):
    hunt_id, _ = hunt
    mailalerts.ingest(load("homegate_2.eml"))
    from dealcourier.realestate import scrape
    from dealcourier.scrapers.base import RawListing

    session = get_session()
    raw = RawListing(platform="flatfox", platform_id="ff2", title="Full ad", price=1740, url="u",
                     latitude=47.39, longitude=8.53, geo_precision="exact",
                     property_details={"offer_type": "rent", "category": "apartment", "smg_id": "4003537491"})
    [flatfox_id] = scrape.store(session, hunt_id, [raw], set())
    session.close()
    [email_copy] = stored(platform="homegate")
    assert email_copy.duplicate_of_id == flatfox_id
    assert stored(platform="flatfox")[0].duplicate_of_id is None


def test_guaranteed_must_haves_are_not_asked_again(hunt):
    from dealcourier.realestate.criteria import Criteria
    from dealcourier.realestate.evaluator import facts_text, filter_questions

    hunt_id, _ = hunt
    mailalerts.ingest(load("homegate_2.eml"))
    session = get_session()
    item = session.get(SearchItem, hunt_id)
    listing = session.query(Listing).filter_by(platform="homegate").one()
    criteria = Criteria.from_item(item)
    assert filter_questions(item, criteria, listing) == []
    assert filter_questions(item, criteria, None)  # a scraped listing is still asked
    facts = facts_text(listing)
    assert "has a balcony" in facts and "not on the ground floor" in facts
    assert "imported from an alert email" in facts
    session.close()


# ─── Mailbox ───────────────────────────────────────────────────────────────

class FakeIMAP:
    """Enough of imaplib.IMAP4_SSL for the poller, recording what it was asked."""

    messages: dict[int, tuple[str, bytes]] = {}
    calls: list = []

    def __init__(self, host, timeout=None):
        pass

    def login(self, user, password):
        FakeIMAP.calls.append(("login", user))

    def select(self, box, readonly=False):
        FakeIMAP.calls.append(("select", box, readonly))
        return "OK", [b"1"]

    def response(self, name):
        return name, [b"42"]

    def uid(self, command, *args):
        FakeIMAP.calls.append(("uid", command) + args)
        if command == "search":
            who = args[-1]
            low = None
            if "UID" in args:
                low = int(args[args.index("UID") + 1].split(":")[0])
            hits = [u for u, (sender, _) in self.messages.items() if who in sender]
            if low is not None:
                # Real IMAP: "n:*" returns the newest message even below n.
                hits = [u for u in hits if u >= low] or hits[-1:]
            return "OK", [" ".join(map(str, sorted(hits))).encode()]
        if command == "fetch":
            assert args[1] == "(BODY.PEEK[])", "must not mark messages read"
            return "OK", [(b"x", self.messages[int(args[0])][1])]
        raise AssertionError(command)

    def logout(self):
        pass


def test_poller_is_read_only_and_never_repeats(hunt, monkeypatch):
    from dealcourier.config import get_config

    cfg = get_config()
    monkeypatch.setattr(cfg, "mail_alert_user", "alerts@example.com")
    monkeypatch.setattr(cfg, "mail_alert_password", "secret")
    monkeypatch.setattr(mailalerts.imaplib, "IMAP4_SSL", FakeIMAP)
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
    client = TestClient(app)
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
    mailalerts.ingest(is24)
    mailalerts.ingest([hg])
    [first] = stored(platform="immoscout24")
    [second] = stored(platform="homegate")
    assert first.duplicate_of_id is None and second.duplicate_of_id == first.id

    # The full Flatfox copy arrives last and still wins.
    from dealcourier.realestate import scrape
    from dealcourier.scrapers.base import RawListing

    session = get_session()
    raw = RawListing(platform="flatfox", platform_id="ff9", title="Full ad", price=1800, url="u",
                     latitude=47.39, longitude=8.53, geo_precision="exact",
                     property_details={"offer_type": "rent", "category": "apartment",
                                       "smg_id": first.platform_id})
    [flatfox_id] = scrape.store(session, hunt_id, [raw], set())
    session.close()
    assert stored(platform="immoscout24")[0].duplicate_of_id == flatfox_id
    assert stored(platform="flatfox")[0].duplicate_of_id is None
