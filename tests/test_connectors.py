"""Connectors: one contract suite over every connector's fixtures, then the
per-source rules worth pinning down (prices, Ricardo auctions, tutti/anibis
node shapes). Nothing touches the network: HTTP is an httpx MockTransport
serving tests/fixtures/connectors, IMAP a fake server.
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from dealcourier.connectors import Query, Sighting, registry
from dealcourier.connectors.base import ERRORS, GEO_PRECISIONS, PRICE_PERIODS, parse_price
from dealcourier.connectors.ebay import Ebay
from dealcourier.connectors.flatfox import Flatfox, PIN_LIMIT
from dealcourier.connectors.immobilier import Immobilier, city_slug
from dealcourier.connectors.immostreet import ImmoStreet, full_size_image
from dealcourier.connectors.kleinanzeigen import Kleinanzeigen, astro, listed_at
from dealcourier.connectors.realadvisor import RealAdvisor
from dealcourier.connectors.ricardo import Ricardo
from dealcourier.connectors.tutti import Anibis, Tutti, localized_text

FIXTURES = Path(__file__).parent / "fixtures" / "connectors"
MAIL = Path(__file__).parent / "fixtures" / "mail"

PAGES = {  # url fragment -> fixture (more specific prefixes before general hosts)
    "tutti.ch": "tutti_search.html",
    "anibis.ch": "anibis_search.html",
    "ricardo.ch/api": "ricardo_search.json",
    "flatfox.ch/api/v1/pin/": "flatfox_pins.json",
    "flatfox.ch/api/v1/public-listing/": "flatfox_listings.json",
    "immostreet.ch": "immostreet_search.html",
    "realadvisor.ch": "realadvisor_search.html",
    "immobilier.ch/api/objects/": "immobilier_desc.json",
    "immobilier.ch": "immobilier_search.html",
    "api.ebay.com/identity/": "ebay_token.json",
    "api.ebay.com/buy/browse/": "ebay_search.json",
    "kleinanzeigen.de": "kleinanzeigen_search.html",
}

QUERIES = {  # connector -> one query per type it answers
    "tutti": [Query("text", {"term": "m720q"}),
              Query("area", {"label": "Dietikon", "lat": 47.40, "lon": 8.40, "radius_km": 5},
                    {"offer_type": "rent", "categories": ["apartment", "room"]})],
    "anibis": [Query("text", {"term": "sofa"})],
    "ricardo": [Query("text", {"term": "switch"})],
    "ebay": [Query("text", {"term": "thinkpad"})],
    "kleinanzeigen": [Query("text", {"term": "thinkpad"})],
    "flatfox": [Query("area", {"label": "Schaffhausen", "lat": 47.6962, "lon": 8.6324, "radius_km": 3},
                      {"offer_type": "rent", "categories": ["apartment", "room"], "price_max": 2500})],
    "immostreet": [Query("area", {"label": "Zürich", "lat": 47.38, "lon": 8.53, "radius_km": 4},
                         {"offer_type": "rent", "categories": ["apartment"]})],
    "realadvisor": [Query("area", {"label": "Zürich", "lat": 47.41, "lon": 8.53, "radius_km": 3},
                          {"offer_type": "rent", "categories": ["apartment"]})],
    "immobilier": [Query("area", {"label": "Zürich", "lat": 47.38, "lon": 8.53, "radius_km": 4},
                         {"offer_type": "rent", "categories": ["apartment"]})],
    "mailbox": [Query("inbox", {"cursor": None})],
}


def serve(connector, status=200, body=None):
    """Answer every request from the fixtures, or with `status` / `body`."""
    def handler(request: httpx.Request) -> httpx.Response:
        if status != 200 or body is not None:
            return httpx.Response(status, text=body or "", headers={"Retry-After": "120"})
        for fragment, name in PAGES.items():
            if fragment in str(request.url):
                content = (FIXTURES / name).read_bytes()
                if "public-listing" in fragment:  # only the listings asked for
                    asked = request.url.params.get_list("pk")
                    content = json.dumps({"results": [r for r in json.loads(content)["results"]
                                                      if str(r["pk"]) in asked]}).encode()
                return httpx.Response(200, content=content)
        return httpx.Response(404)

    connector._client = httpx.Client(transport=httpx.MockTransport(handler))
    connector.min_gap = 0.0
    return connector


class FakeIMAP:
    """Enough of imaplib.IMAP4_SSL for the mailbox, recording what it was asked."""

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


@pytest.fixture(autouse=True)
def ebay_keys(db, monkeypatch):
    from dealcourier.config import get_config

    monkeypatch.setattr(get_config(), "ebay_client_id", "app-id")
    monkeypatch.setattr(get_config(), "ebay_client_secret", "cert-id")


@pytest.fixture()
def mailbox_server(db, monkeypatch):
    import dealcourier.connectors.mailbox as mailbox
    from dealcourier.config import get_config

    cfg = get_config()
    monkeypatch.setattr(cfg, "mail_alert_user", "alerts@example.com")
    monkeypatch.setattr(cfg, "mail_alert_password", "secret")
    monkeypatch.setattr(mailbox.imaplib, "IMAP4_SSL", FakeIMAP)
    FakeIMAP.calls = []
    FakeIMAP.messages = {
        7: ("homegate.ch", (MAIL / "homegate_2.eml").read_bytes()),
        8: ("immoscout24.ch", (MAIL / "immoscout24_1.eml").read_bytes()),
        9: ("comparis.ch", (MAIL / "comparis_20.eml").read_bytes()),
    }
    return FakeIMAP


# ─── The contract ──────────────────────────────────────────────────────────

def test_every_connector_is_covered_by_the_suite():
    assert set(QUERIES) == set(registry())
    for name, cls in registry().items():
        assert cls.name == name and cls.query_types
        assert {q.type for q in QUERIES[name]} == cls.query_types


@pytest.mark.parametrize("name", sorted(QUERIES))
def test_contract(name, db, mailbox_server):
    connector = serve(registry()[name]())
    for query in QUERIES[name]:
        result = connector.fetch(query)
        assert result.error is None, (name, query.type)
        assert result.sightings, (name, query.type)
        assert result.seconds >= 0
        for s in result.sightings:
            assert isinstance(s, Sighting)
            assert s.source in connector.sources
            assert s.source_id and isinstance(s.source_id, str)
            assert s.url.startswith("https://") and s.title.strip()
            assert s.price is None or (isinstance(s.price, int) and s.price >= 0)
            # eBay is international: each item carries its own currency.
            assert len(s.currency) == 3 and s.currency == (connector.currency or s.currency)
            assert s.price_period in PRICE_PERIODS
            assert connector.country is None or s.country == connector.country
            assert s.geo_precision in GEO_PRECISIONS + (None,)
            assert (s.lat is None) == (s.lon is None) == (s.geo_precision is None)
            assert all(isinstance(u, str) and u.startswith("https://") for u in s.images)
            json.dumps(s.attributes)  # stored as JSON from stage 3 on
            assert isinstance(s.seen_at, datetime)
        assert len({s.source_id for s in result.sightings}) == len(result.sightings)
    connector.close()


@pytest.mark.parametrize("name", sorted(set(QUERIES) - {"mailbox"}))
@pytest.mark.parametrize("status, body, error", [
    (403, None, "blocked"), (429, None, "blocked"), (503, None, "transient"),
    (401, None, "auth"), (200, "<html>maintenance</html>", "format"), (200, "{]", "format"),
])
def test_failures_are_classified_never_raised(name, status, body, error, db):
    connector = serve(registry()[name](), status, body)
    for query in QUERIES[name]:
        result = connector.fetch(query)
        assert result.error == error and result.sightings == []
        assert result.error in ERRORS
        if status == 429:
            assert result.retry_after == 120


def test_mailbox_failures(db, monkeypatch):
    from dealcourier.config import get_config
    from dealcourier.connectors.mailbox import Mailbox

    assert Mailbox().fetch(QUERIES["mailbox"][0]).error == "auth"  # not configured
    cfg = get_config()
    monkeypatch.setattr(cfg, "mail_alert_user", "a@example.com")
    monkeypatch.setattr(cfg, "mail_alert_password", "x")

    def unreachable(host, timeout=None):
        raise OSError("network unreachable")

    monkeypatch.setattr("dealcourier.connectors.mailbox.imaplib.IMAP4_SSL", unreachable)
    assert Mailbox().fetch(QUERIES["mailbox"][0]).error == "transient"


def test_mailbox_cursor_never_repeats(mailbox_server):
    from dealcourier.connectors.mailbox import Mailbox

    first = Mailbox().fetch(QUERIES["mailbox"][0])
    assert first.cursor == {"uidvalidity": "42", "last_uid": 9, "emails": 3}
    assert ("select", "INBOX", True) in mailbox_server.calls
    again = Mailbox().fetch(Query("inbox", {"cursor": first.cursor}))
    assert again.sightings == [] and again.cursor["last_uid"] == 9


def test_area_queries_skip_known_ids(db):
    connector = serve(registry()["flatfox"]())
    query = QUERIES["flatfox"][0]
    all_ids = {s.source_id for s in connector.fetch(query).sightings}
    known = {sorted(all_ids)[0]}
    query.filters["known_ids"] = known
    assert {s.source_id for s in connector.fetch(query).sightings} == all_ids - known


def test_drift_is_reported_as_a_format_error(db):
    connector = Tutti()
    good = [Sighting("tutti", str(i), "https://x", "t", price=1, postcode="8000") for i in range(5)]
    broken = [Sighting("tutti", str(i), "https://x", "") for i in range(5)]
    connector._fetch = lambda query: good
    for _ in range(3):
        assert connector.fetch(Query("text", {"term": "x"})).error is None
    connector._fetch = lambda query: broken
    assert connector.fetch(Query("text", {"term": "x"})).error == "format"


def test_wrong_query_type_is_a_programming_error(db):
    with pytest.raises(ValueError):
        Ricardo().fetch(Query("area", {}))


# ─── Shared price parser ───────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("250.-", 250), ("1'500.-", 1500), ("1’500.-", 1500), ("99", 99), ("CHF 42.-", 42),
    ("Gratis", 0), ("Zu verschenken", 0), ("gratis abzugeben", 0),  # free is 0, not None
    ("Verhandlungsbasis", None), ("", None), (None, None),
    ("1'890.- pro Monat", 1890), ("CHF 2’450.–/Mt.", 2450), ("2450", 2450),
    ("CHF 1’740.–", 1740), ("CHF 1,845", 1845), ("CHF 2’450.00", 2450), ("Preis auf Anfrage", None),
])
def test_parse_price(raw, expected):
    assert parse_price(raw) == expected


# ─── Ricardo auction / hybrid ──────────────────────────────────────────────

def article(hours_from_now=None, buy_now=None, bid=None, has_auction=False):
    a = {"id": "1", "title": "thing", "hasAuction": has_auction, "hasBuyNow": buy_now is not None}
    if buy_now is not None:
        a["buyNowPrice"] = buy_now
    if bid is not None:
        a["bidPrice"] = bid
    if hours_from_now is not None:
        end = datetime.now(timezone.utc) + timedelta(hours=hours_from_now)
        a["endDate"] = end.isoformat().replace("+00:00", "Z")
    return a


@pytest.fixture()
def ricardo(db):
    return Ricardo(timeout=5)


def test_plain_buy_now(ricardo):
    s = ricardo.parse(article(buy_now=200), {"ending_too_far_out": 0})
    assert s.price == 200 and s.attributes["has_buy_now"] is True
    assert s.attributes["auction_end_at"] is None


def test_pure_auction_kept_when_closing_soon(ricardo):
    """An auction ending in two hours is exactly the actionable case."""
    s = ricardo.parse(article(hours_from_now=2, bid=50, has_auction=True), {"ending_too_far_out": 0})
    assert s.attributes["has_buy_now"] is False and s.attributes["auction_end_at"] and s.price == 50


def test_pure_auction_dropped_when_ending_too_far_out(ricardo):
    """A lot closing in three weeks is not something to act on now, and its
    price is a current bid that will have moved long before it matters."""
    stats = {"ending_too_far_out": 0}
    assert ricardo.parse(article(hours_from_now=24 * 21, bid=50, has_auction=True), stats) is None
    assert stats["ending_too_far_out"] == 1


def test_hybrid_survives_however_far_out_it_ends(ricardo):
    """A hybrid can be bought outright now, so the deadline is irrelevant --
    and it is priced at the buy-now price, not the (rising) current bid."""
    stats = {"ending_too_far_out": 0}
    s = ricardo.parse(article(hours_from_now=24 * 21, buy_now=300, bid=50, has_auction=True), stats)
    assert s.price == 300 and s.attributes["has_buy_now"] is True
    assert s.attributes["auction_end_at"] is not None  # auction component still recorded
    assert stats["ending_too_far_out"] == 0


def test_auction_end_is_naive_utc(ricardo):
    """The DB column is tz-naive; a tz-aware value would compare wrongly."""
    s = ricardo.parse(article(hours_from_now=2, bid=10, has_auction=True), {"ending_too_far_out": 0})
    assert datetime.fromisoformat(s.attributes["auction_end_at"]).tzinfo is None


def test_unpriced_article_rejected(ricardo):
    assert ricardo.parse(article(), {"ending_too_far_out": 0}) is None


# ─── tutti / anibis nodes ──────────────────────────────────────────────────
# Both sites moved title and body into a nested `localization` object. It broke
# anibis outright (no title meant every edge was dropped) and broke tutti
# silently, which was worse: listings kept arriving with empty titles and the
# evaluator kept paying to price them.

def node(**over):
    n = {
        "listingID": "123",
        "localization": {"title": "Lenovo ThinkCentre M720q", "body": "16GB, 512GB SSD"},
        "formattedPrice": "370.-",
        "primaryCategory": {"categoryID": "computers"},
        "postcodeInformation": {"postcode": "5210", "locationName": "Windisch"},
        "seoInformation": {"deSlug": "aargau/computer/m720q"},
    }
    n.update(over)
    return n


@pytest.mark.parametrize("raw,title,body", [
    ({"localization": {"title": "T", "body": "B"}}, "T", "B"),
    ({"title": "T", "body": "B"}, "T", "B"),              # pre-rename fallback
    ({"localization": {"title": "T"}}, "T", ""),           # body may be absent
    ({"localization": None, "title": "T"}, "T", ""),       # null localization
    ({}, "", ""),
])
def test_localized_text_reads_either_shape(raw, title, body):
    assert localized_text(raw) == (title, body)


@pytest.mark.parametrize("cls", [Tutti, Anibis])
def test_title_and_body_come_from_localization(db, cls):
    s = cls().parse(node())
    assert (s.title, s.text) == ("Lenovo ThinkCentre M720q", "16GB, 512GB SSD")
    assert s.attributes["category"] == "computers" and "offer_type" not in s.attributes


def test_tutti_falls_back_to_the_id_only_url_without_a_slug(db):
    assert Tutti().parse(node()).url.endswith("/aargau/computer/m720q/123")
    # A null deSlug is now common; an empty url would make the listing
    # unopenable from its notification.
    assert Tutti().parse(node(seoInformation={"deSlug": None})).url == "https://www.tutti.ch/de/vi/123"


def test_tutti_drops_an_untitled_node_rather_than_pricing_a_blank(db):
    assert Tutti().parse(node(localization={})) is None


def test_tutti_warns_when_only_some_edges_parse(db, caplog):
    page = ('<script id="__NEXT_DATA__" type="application/json">'
            + json.dumps({"props": {"pageProps": {"dehydratedState": {"queries": [
                {"state": {"data": {"listings": {"edges": [
                    {"node": node()}, {"node": node(localization={})}]}}}}]}}}})
            + "</script>")
    connector = serve(Tutti(), 200, page)
    with caplog.at_level("WARNING", logger="dealcourier.connectors.tutti"):
        result = connector.fetch(Query("text", {"term": "m720q"}))
    assert len(result.sightings) == 1 and result.error is None
    assert "parsed 1 of 2 edges" in caplog.text


def test_anibis_zero_postcode_means_none(db):
    assert Anibis().parse(node(postcodeInformation={"postcode": 0})).postcode is None


# ─── eBay ──────────────────────────────────────────────────────────────────
# The fixture follows the Browse API's published schema (item_summary/search).

def ebay_item(**over):
    item = {"itemId": "v1|1|0", "legacyItemId": "1", "title": "thing",
            "itemWebUrl": "https://www.ebay.ch/itm/1", "buyingOptions": ["FIXED_PRICE"],
            "price": {"value": "120.50", "currency": "CHF"}}
    item.update(over)
    return item


def recorded(connector) -> list[httpx.Request]:
    """Requests the connector makes, still answered from the fixtures."""
    seen = []
    handler = serve(connector)._client._transport.handler
    connector._client = httpx.Client(transport=httpx.MockTransport(
        lambda request: seen.append(request) or handler(request)))
    return seen


def test_ebay_search_reads_items_and_places_them(db):
    result = serve(Ebay()).fetch(QUERIES["ebay"][0])
    by_id = {s.source_id: s for s in result.sightings}
    assert set(by_id) == {"256001234567", "187654321098"}       # the untitled one is dropped
    ch, de = by_id["256001234567"], by_id["187654321098"]
    assert (ch.price, ch.currency, ch.country, ch.place) == (489, "CHF", "CH", "Zürich")
    assert ch.postcode is None                                   # anonymised "80**"
    assert ch.attributes["best_offer"] and ch.attributes["shipping_cost"] == 9
    assert ch.attributes["commercial"] and len(ch.images) == 2
    assert (de.price, de.country, de.postcode) == (353, "DE", None)
    assert de.attributes["shipping_cost"] is None


def test_ebay_asks_with_a_token_for_the_configured_site(db):
    connector = Ebay()
    seen = recorded(connector)
    connector.fetch(QUERIES["ebay"][0])
    connector.fetch(QUERIES["ebay"][0])
    token, search = seen[0], seen[1]
    assert token.method == "POST" and "client_credentials" in token.content.decode()
    assert search.headers["Authorization"] == "Bearer v^1.1#test-application-token"
    assert search.headers["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_CH"
    assert "deliveryCountry:CH" in search.url.params["filter"]
    assert "AUCTION" in search.url.params["filter"]
    assert len(seen) == 3                                        # the token is reused


def test_ebay_without_keys_is_off(db, monkeypatch):
    from dealcourier.config import get_config

    monkeypatch.setattr(get_config(), "ebay_client_secret", "")
    assert not Ebay.configured()
    assert Ebay().fetch(QUERIES["ebay"][0]).error == "auth"


def test_ebay_auctions(db):
    soon = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    late = (datetime.now(timezone.utc) + timedelta(days=21)).isoformat().replace("+00:00", "Z")
    ebay = Ebay()
    auction = ebay.parse(ebay_item(buyingOptions=["AUCTION"], itemEndDate=soon, bidCount=3,
                                   currentBidPrice={"value": "40.00", "currency": "CHF"}))
    assert auction.price == 40 and auction.attributes["has_buy_now"] is False
    assert datetime.fromisoformat(auction.attributes["auction_end_at"]).tzinfo is None
    assert ebay.parse(ebay_item(buyingOptions=["AUCTION"], itemEndDate=late)) is None
    hybrid = ebay.parse(ebay_item(buyingOptions=["AUCTION", "FIXED_PRICE"], itemEndDate=late,
                                  currentBidPrice={"value": "40.00", "currency": "CHF"}))
    assert hybrid.price == 120 and hybrid.attributes["auction_end_at"]


def test_ebay_empty_result_is_not_an_error(db):
    def handler(request):
        if "identity" in str(request.url):
            return httpx.Response(200, content=(FIXTURES / "ebay_token.json").read_bytes())
        return httpx.Response(200, json={"total": 0, "limit": 50, "offset": 0})

    connector = Ebay()
    connector._client = httpx.Client(transport=httpx.MockTransport(handler))
    answer = connector.fetch(QUERIES["ebay"][0])
    assert answer.error is None and answer.sightings == []


# ─── Kleinanzeigen ─────────────────────────────────────────────────────────
# The fixture is a real search page cut down to its result island: four
# offers (one "VB"), a sponsored slot and a wanted ad.

def test_kleinanzeigen_reads_the_result_island(db):
    result = serve(Kleinanzeigen()).fetch(QUERIES["kleinanzeigen"][0])
    assert result.error is None and len(result.sightings) == 4   # no sponsored slot, no wanted ad
    first = result.sightings[0]
    assert (first.source_id, first.price, first.currency, first.country) == ("3314788604", 399, "EUR", "DE")
    assert (first.postcode, first.place) == ("44649", "Herne")
    assert first.url.startswith("https://www.kleinanzeigen.de/s-anzeige/")
    assert first.attributes["commercial"] and first.attributes["shipping"]
    assert [s.price for s in result.sightings if s.attributes["negotiable"]] == [150]


def test_kleinanzeigen_asks_only_what_robots_allows(db):
    connector = Kleinanzeigen()
    seen = recorded(connector)
    connector.fetch(Query("text", {"term": "Kühl Schrank"}))
    # Page one of a plain keyword search: radius, price, sort and paging
    # paths are disallowed.
    assert seen[0].url.raw_path.decode() == "/s-k%C3%BChl-schrank/k0"


def test_kleinanzeigen_empty_result_is_not_an_error(db):
    page = ('<span id="srp-breadcrumb-summary">Es wurden keine Ergebnisse gefunden.</span>'
            '<section id="empty-result">Es wurden leider keine Ergebnisse gefunden.</section>')
    result = serve(Kleinanzeigen(), 200, page).fetch(QUERIES["kleinanzeigen"][0])
    assert result.error is None and result.sightings == []


@pytest.mark.parametrize("raw,price,negotiable", [
    ("1.990 €", 1990, False), ("26.500 € VB", 26500, True), ("VB", None, True),
    (" Zu verschenken", 0, False), ("", None, False),
])
def test_kleinanzeigen_prices(db, raw, price, negotiable):
    s = Kleinanzeigen().parse({"id": 1, "title": "Sofa", "seoLink": "/s-anzeige/sofa/1", "price": raw})
    assert s.price == price and s.attributes["negotiable"] is negotiable


@pytest.mark.parametrize("title", ["Suche: ThinkPad X1", "X1 Carbon gesucht", "ANKAUF alle Konsolen"])
def test_kleinanzeigen_drops_wanted_ads(db, title):
    assert Kleinanzeigen().parse({"id": 1, "title": title, "seoLink": "/s-anzeige/x/1", "price": "5 €"}) is None


def test_astro_props_decoding():
    assert astro({"a": [0, 1], "b": [1, [[0, "x"], [0, {"c": [0, None]}]]], "d": [0]}) == \
        {"a": 1, "b": ["x", {"c": None}], "d": None}


def test_kleinanzeigen_dates():
    assert listed_at("29.09.2026") == "2026-09-29"
    assert listed_at("Heute, 00:19").endswith("T00:19")
    assert listed_at("") is None


# ─── ImmoStreet, RealAdvisor (data-props), Immobilier, Flatfox quadtree ────

def test_immostreet_parses_gallery_smg_id_and_flags(db):
    res = serve(ImmoStreet()).fetch(QUERIES["immostreet"][0])
    assert res.error is None and len(res.sightings) == 3
    first = res.sightings[0]
    assert first.source_id == "4003677993"
    assert first.attributes["smg_id"] == "4003677993"
    assert first.attributes["via"] == "homegate"
    assert first.geo_precision == "exact"
    assert first.images and all("/tn/" not in u for u in first.images)
    assert "/tn/" in (first.attributes["thumbnail"] or "")
    assert first.attributes["is_temporary"] is True
    assert full_size_image("https://media2.homegate.ch/listings/v2/a/1/image/b.jpg/tn/743/640") == \
        "https://media2.homegate.ch/listings/v2/a/1/image/b.jpg"


def test_immostreet_immoscout24_link_and_empty_result(db):
    article = (
        '<article class="results-item" data-map-item="4003679706" data-map-address="false" '
        'data-map-location=\'{"lat":47.46,"lng":8.96}\'>'
        '<a class="link" href="https://www.immoscout24.ch/mieten/4003679706?utm_source=is" '
        'data-ad-id="4003679706">Adresse auf Anfrage</a>'
        '<div class="price results-price"><span class="amount">1\'450</span></div>'
        '<h2 class="title">Schöne 2.5 Zimmer Wohnung</h2>'
        '<div class="location">Adresse auf Anfrage, 8360 Eschlikon TG</div>'
        '<ul class="attributes results-attributes"><li><span class="key">Zimmer</span>'
        '<span class="value">2.5</span></li></ul></article>'
    )
    [s] = ImmoStreet().parse_page(f"<h1>Wohnung mieten: 8360</h1>{article}", "rent", "apartment")
    assert s.url == "https://www.immoscout24.ch/mieten/4003679706"
    assert s.attributes["via"] == "immoscout24" and s.attributes["smg_id"] == "4003679706"
    assert s.geo_precision == "address" and s.postcode == "8360"
    assert s.attributes["rooms"] == 2.5 and s.price == 1450

    empty_html = "<h1>Wohnung mieten: Baden</h1><div>Es sind keine Objekte mit Ihren Suchkriterien verfügbar.</div>"
    empty = serve(ImmoStreet(), 200, empty_html).fetch(QUERIES["immostreet"][0])
    assert empty.error is None and empty.sightings == []


def test_immostreet_switzerland_fallback_retries_postcode(db):
    ImmoStreet._slugs.clear()
    seen_urls: list[str] = []
    fixture = (FIXTURES / "immostreet_search.html").read_text(encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if "/in-zuerich" in str(request.url):
            return httpx.Response(200, text="<h1>Wohnung mieten: Switzerland</h1>")
        return httpx.Response(200, text=fixture)

    c = ImmoStreet()
    c.min_gap = 0.0
    c._client = httpx.Client(transport=httpx.MockTransport(handler))
    res = c.fetch(Query("area", {"label": "Zürich", "lat": 47.38, "lon": 8.53, "radius_km": 4},
                          {"offer_type": "rent", "categories": ["apartment"], "known_ids": {"4003677993"}}))
    assert len(seen_urls) >= 2 and "/in-zuerich" in seen_urls[0] and "/in-80" in seen_urls[1]
    assert "4003677993" not in {s.source_id for s in res.sightings}
    assert res.error is None and len(res.sightings) == 2


def test_immobilier_parses_gross_rent_images_and_description(db):
    res = serve(Immobilier()).fetch(QUERIES["immobilier"][0])
    assert res.error is None and len(res.sightings) == 3
    first = res.sightings[0]
    assert first.source_id == "1625372"
    assert first.price == 1710 and first.attributes["rent_net"] == 1580 and first.attributes["rent_charges"] == 130
    assert first.geo_precision == "exact" and first.postcode and first.postcode.startswith("80")
    assert first.images and all("/full/" in u for u in first.images)
    assert "Hottingen" in first.title and "Gemeindestrasse" in (first.address or "")
    assert "Balkon" in first.text

    # 404 on /description must not fail the batch.
    c = Immobilier()
    c.min_gap = 0.0
    search_bytes = (FIXTURES / "immobilier_search.html").read_bytes()
    c._client = httpx.Client(transport=httpx.MockTransport(
        lambda req: httpx.Response(404) if "/api/objects/" in str(req.url) else httpx.Response(200, content=search_bytes)
    ))
    res2 = c.fetch(QUERIES["immobilier"][0])
    assert res2.error is None and len(res2.sightings) == 3


def test_immobilier_empty_and_city_slugs(db):
    empty = serve(Immobilier(), 200, '<div data-count="0"></div>').fetch(QUERIES["immobilier"][0])
    assert empty.error is None and empty.sightings == []
    assert city_slug({"lat": 46.2044, "lon": 6.1432}) == "genf"
    assert city_slug({"lat": 47.3970, "lon": 8.6180}) == "dubendorf"
    assert city_slug({"lat": 47.1368, "lon": 7.2468}) == "biel-bienne"
    assert city_slug({"lat": 47.38, "lon": 8.535}) == "zurich"  # nearest postcode is 8018 Zürich PF
    from dealcourier.connectors.immostreet import slug_candidates as is_slugs
    assert is_slugs({"lat": 47.38, "lon": 8.535})[0] == "zuerich"


def test_realadvisor_data_props_clickout_and_detail_enrichment(db):
    import html as html_mod

    search_record = {
        "id": 24067301, "title": "1.5 Zimmer-Wohnung", "offer_type": "rent",
        "gross_rent_monthly": 1490, "route": "Fluhmattstrasse", "street_number": "31",
        "postcode": "5400", "locality": "Baden", "state": "Aargau", "portal": "immoscout24",
        "lat": 47.474, "lng": 8.307, "number_of_rooms": 1.5, "computed_surface": 40,
        "agency_name": "Test AG", "created_at": "2026-12-04T10:00:00Z",
    }
    detail_record = {
        **search_record, "original_id": "4003670701", "description": "Hell und <b>ruhig</b>.",
        "living_surface": 40, "rent_net_monthly": 1290, "rent_extra": 200,
        "gross_rent_m2yearly": 387, "has_balcony": True,
        "images": [{"file_name": "IDX/smg/images/one.jpg", "bucket_name": "aggregator-images"},
                   {"file_name": "IDX/smg/images/two.jpg", "bucket_name": "aggregator-images"}],
    }
    search_props = html_mod.escape(json.dumps({"listings": [search_record]}), quote=True)
    import base64
    enc = base64.urlsafe_b64encode(b"https://storage.googleapis.com/aggregator-images/IDX/smg/images/one.jpg").decode().rstrip("=")
    search_html = (
        f'<div data-props="{search_props}"></div>'
        f'<a href="/de/listing-clickout?id=abc&amp;listingSlug=31-fluhmattstrasse-5400-baden-YZXW-9G9O">'
        f'<img src="https://img.realadvisor.ch/_/rs:fill:380:214:1:0/{enc}">'
        f'<ul><li>Balkon</li></ul></a>'
    )
    detail_props = html_mod.escape(json.dumps({"listing": detail_record}), quote=True)
    detail_html = f'<div data-props="{detail_props}"></div>'

    c = RealAdvisor()
    c.min_gap = 0.0
    c._client = httpx.Client(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, text=detail_html if "YZXW-9G9O" in str(req.url) else search_html)
    ))
    res = c.fetch(Query("area", {"label": "Baden", "lat": 47.474, "lon": 8.307, "radius_km": 3, "realadvisor_slug": "5400-baden"},
                        {"offer_type": "rent", "categories": ["apartment"]}))
    assert res.error is None and len(res.sightings) == 1
    s = res.sightings[0]
    assert s.url == "https://realadvisor.ch/de/mieten/wohnung/31-fluhmattstrasse-5400-baden-YZXW-9G9O"
    assert s.attributes["smg_id"] == "4003670701"
    assert s.attributes["rent_net"] == 1290 and s.attributes["rent_charges"] == 200
    assert "balcony" in s.attributes["features"]
    assert len(s.images) == 2 and "Hell und ruhig." in s.text


def test_flatfox_subdivides_saturated_bboxes(db):
    calls: list[dict] = []
    full_pins = [{"pk": i, "latitude": 47.38, "longitude": 8.53} for i in range(1, PIN_LIMIT + 1)]
    quad_pins = {
        0: [{"pk": 1, "latitude": 47.38, "longitude": 8.53}, {"pk": 9001, "latitude": 47.38, "longitude": 8.53}],
        1: [{"pk": 9002, "latitude": 47.38, "longitude": 8.53}],
        2: [],
        3: [{"pk": 9001, "latitude": 47.38, "longitude": 8.53}],  # duplicate across boundary
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if "/api/v1/pin/" in str(request.url):
            idx = len(calls)
            calls.append(dict(request.url.params))
            payload = full_pins if idx == 0 else quad_pins[idx - 1]
            return httpx.Response(200, json=payload)
        return httpx.Response(200, json={"results": []})

    c = Flatfox()
    c.min_gap = 0.0
    c._client = httpx.Client(transport=httpx.MockTransport(handler))
    res = c.fetch(Query("area", {"label": "Zürich", "lat": 47.38, "lon": 8.53, "radius_km": 3},
                        {"offer_type": "rent", "categories": ["apartment"]}))
    assert res.error is None
    assert len(calls) == 5  # 1 root + 4 quadrants
    assert res.present == {"1", "9001", "9002"}
