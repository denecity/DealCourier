"""Scraper parsing: shared price handling and Ricardo's auction/hybrid logic."""

from datetime import datetime, timedelta, timezone

import pytest
from unittest.mock import patch

from dealcourier.scrapers.base import BaseScraper
from dealcourier.scrapers.ricardo import RicardoScraper


# ─── Shared price parser ──────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("250.-", 250),
    ("1'500.-", 1500),
    ("1’500.-", 1500),      # typographic apostrophe
    ("99", 99),
    ("CHF 42.-", 42),
    ("Gratis", 0),          # free listings parse to 0, not None
    ("Zu verschenken", 0),
    ("gratis abzugeben", 0),
    ("Verhandlungsbasis", None),
    ("", None),
    (None, None),
])
def test_parse_price(raw, expected):
    assert BaseScraper.parse_price(raw) == expected


# ─── Ricardo auction / hybrid ──────────────────────────────────────

def article(hours_from_now=None, buy_now=None, bid=None, has_auction=False):
    a = {"id": "1", "title": "thing", "hasAuction": has_auction,
         "hasBuyNow": buy_now is not None}
    if buy_now is not None:
        a["buyNowPrice"] = buy_now
    if bid is not None:
        a["bidPrice"] = bid
    if hours_from_now is not None:
        end = datetime.now(timezone.utc) + timedelta(hours=hours_from_now)
        a["endDate"] = end.isoformat().replace("+00:00", "Z")
    return a


@pytest.fixture()
def scraper(db):
    return RicardoScraper(timeout=5)


def test_plain_buy_now(scraper):
    r = scraper._parse_article(article(buy_now=200), {"ending_too_far_out": 0})
    assert r.price == 200 and r.has_buy_now is True and r.auction_end_at is None


def test_pure_auction_kept_when_closing_soon(scraper):
    """An auction ending in two hours is exactly the actionable case."""
    r = scraper._parse_article(
        article(hours_from_now=2, bid=50, has_auction=True), {"ending_too_far_out": 0})
    assert r.has_buy_now is False and r.auction_end_at is not None and r.price == 50


def test_pure_auction_dropped_when_ending_too_far_out(scraper):
    """A lot closing in three weeks is not something to act on now, and the
    price stored for it is a current bid that will have moved long before it
    matters."""
    stats = {"ending_too_far_out": 0}
    r = scraper._parse_article(
        article(hours_from_now=24 * 21, bid=50, has_auction=True), stats)
    assert r is None and stats["ending_too_far_out"] == 1


def test_hybrid_survives_however_far_out_it_ends(scraper):
    """A hybrid can be bought outright right now, so the auction deadline is
    irrelevant to it -- and it is priced at the buy-now price, not the
    (rising) current bid."""
    stats = {"ending_too_far_out": 0}
    r = scraper._parse_article(
        article(hours_from_now=24 * 21, buy_now=300, bid=50, has_auction=True), stats)
    assert r is not None
    assert r.price == 300
    assert r.has_buy_now is True
    assert r.auction_end_at is not None     # auction component still recorded
    assert stats["ending_too_far_out"] == 0


def test_auction_end_is_naive_utc(scraper):
    """The DB column is tz-naive; a tz-aware value would compare wrongly."""
    r = scraper._parse_article(
        article(hours_from_now=2, bid=10, has_auction=True), {"ending_too_far_out": 0})
    assert r.auction_end_at.tzinfo is None


def test_unpriced_article_rejected(scraper):
    assert scraper._parse_article(article(), {"ending_too_far_out": 0}) is None


# ─── Per-term log line ───────────────────────────────────────────────────

def _term_scraper(per_term):
    """A scraper whose search() returns `per_term[term]` listings."""
    from dealcourier.scrapers.base import BaseScraper, RawListing

    return type("FakeScraper", (BaseScraper,), {
        "platform": "tutti", "delay": 0.0, "max_terms": 0,
        "__init__": lambda self: None,
        "search": lambda self, term: [
            RawListing(platform="tutti", platform_id=f"{term}-{i}", title="t",
                       price=1, url="u")
            for i in range(per_term.get(term, 0))
        ],
    })()


def test_term_log_reports_database_new_not_a_running_total(caplog):
    """The old line ended in "N total unique", a within-run dedupe counter that
    stopped meaning anything once every listing was checked against the whole
    database. What matters per term is how many postings were genuinely new."""
    scraper = _term_scraper({"alpha": 9})

    with caplog.at_level("INFO", logger="dealcourier.scrapers.tutti"):
        # The handler reports 2 of the 9 as new to the database.
        scraper.search_multiple(["alpha"], on_term=lambda t, l, s: 2)

    line = caplog.records[-1].getMessage()
    assert "9 found" in line and "2 new" in line
    assert "total unique" not in line


def test_term_log_falls_back_when_there_is_no_handler(caplog):
    """Without a caller there is nothing to ask, so the within-run count is the
    honest best available -- but it must still be labelled the same way."""
    scraper = _term_scraper({"alpha": 4})

    with caplog.at_level("INFO", logger="dealcourier.scrapers.tutti"):
        scraper.search_multiple(["alpha"])

    line = caplog.records[-1].getMessage()
    assert "4 found" in line and "4 new" in line


def test_term_log_puts_the_term_last_and_aligns_the_counts(caplog):
    """90 of these scroll past per run; the numbers have to line up into
    columns, which means the variable-length term goes at the end."""
    scraper = _term_scraper({"a": 1, "bbbbbbbbbbbbbbbbbb": 2, "c": 3})

    with caplog.at_level("INFO", logger="dealcourier.scrapers.tutti"):
        scraper.search_multiple(["a", "bbbbbbbbbbbbbbbbbb", "c"],
                                on_term=lambda t, l, s: len(l))

    lines = [r.getMessage() for r in caplog.records]
    assert [l.rsplit("·", 1)[1].strip() for l in lines] == \
        ["a", "bbbbbbbbbbbbbbbbbb", "c"]
    # Everything before the term is a fixed-width column block.
    prefixes = [l.rsplit("·", 1)[0] for l in lines]
    assert len(set(len(p) for p in prefixes)) == 1, prefixes


def test_a_failing_term_still_logs_the_term_last(caplog):
    from dealcourier.scrapers.base import BaseScraper

    def boom(self, term):
        raise RuntimeError("connection reset")

    scraper = _term_scraper({})
    with caplog.at_level("INFO", logger="dealcourier.scrapers.tutti"):
        with patch.object(type(scraper), "search", boom):
            scraper.search_multiple(["some term"], on_term=lambda t, l, s: 0)

    line = caplog.records[-1].getMessage()
    assert "query failed" in line
    assert line.rsplit("·", 1)[1].strip().startswith("some term")
    assert "connection reset" in line
