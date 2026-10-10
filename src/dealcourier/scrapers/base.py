"""Abstract base scraper interface."""

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime


@dataclass
class RawListing:
    """Common listing shape that all scrapers produce."""

    platform: str
    platform_id: str
    title: str
    description: str | None = None
    category: str | None = None
    price: int = 0
    currency: str = "CHF"
    url: str = ""
    image_url: str | None = None
    seller_name: str | None = None
    postcode: str | None = None
    location: str | None = None
    shipping_cost: float = 0.0
    listed_at: datetime | None = None
    # Set when the listing has an auction component. Independent of
    # has_buy_now: a Ricardo listing can be both an auction and a Sofortkauf.
    auction_end_at: datetime | None = None
    # Can it be bought outright right now? True for ordinary fixed-price
    # classifieds, so tutti/anibis leave it at the default.
    has_buy_now: bool = True
    # Which generated term surfaced this listing. Filled in by
    # search_multiple(); individual search() implementations don't set it.
    search_term: str | None = None

    # ─── Property listings only ─────────────────────────────
    # Left at None by every goods scraper. `property_details` being set is what
    # marks a listing as a home rather than an item.
    latitude: float | None = None
    longitude: float | None = None
    geo_precision: str | None = None
    rooms: float | None = None
    living_area_m2: float | None = None
    image_urls: list[str] | None = None
    property_details: dict | None = None


class BaseScraper(ABC):
    """Abstract base class for marketplace scrapers.

    All scrapers must implement the search() method.
    Scrapers should never raise exceptions -- they return empty lists on failure.
    """

    platform: str = ""
    timeout: int = 30
    # Set by each scraper from its own per-shop config key in __init__. How
    # many terms a marketplace gets is decided entirely by the time budget in
    # the scheduler -- a separate cap was a second, redundant answer to the
    # same question and is gone.
    delay: float = 1.0

    # Recognised as "free" by the shared price parser. Free listings are
    # scraped and stored; whether they survive is a per-search-item choice
    # (SearchItem.include_free), not something to silently drop here.
    FREE_MARKERS = ("gratis", "zu verschenken", "geschenkt", "free", "kostenlos")

    @classmethod
    def parse_price(cls, value: str) -> int | None:
        """Parse a Swiss price string. Returns 0 for free, None if unparseable.

        Handles "250.-", "1'500.-", "1’500.–", plain digits and the free
        markers above. Shared so tutti and anibis can't drift apart.
        """
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        if any(marker in text.lower() for marker in cls.FREE_MARKERS):
            return 0
        cleaned = (
            text.replace("'", "").replace("’", "")
                .replace("CHF", "").replace("–", "-").strip()
        )
        match = re.match(r"^(\d+)(?:\.\-|\.\d{2})?$", cleaned)
        if match:
            return int(match.group(1))
        return None

    @staticmethod
    def localized_text(node: dict) -> tuple[str, str]:
        """Pull (title, body) out of a tutti/anibis listing node.

        Both sites moved these two fields into a nested `localization` object,
        anibis first and tutti some weeks later. The old top-level keys are
        still read as a fallback, so a rollback on their side cannot break us a
        second time. Shared for the same reason parse_price is: the two run the
        same GraphQL schema, and one lookup in one place is what stops them
        drifting apart.
        """
        localization = node.get("localization") or {}
        title = localization.get("title") or node.get("title") or ""
        body = localization.get("body") or node.get("body") or ""
        return title, body

    @abstractmethod
    def search(self, term: str) -> list[RawListing]:
        """Search the platform for a term. Returns raw listings."""
        ...

    def search_multiple(self, terms: list[str], on_term=None) -> list[RawListing]:
        """Search multiple terms, deduplicate by platform_id.

        `on_term(term, listings, seconds)` is invoked after every term with just
        that term's newly-seen listings and how long the request took. It exists
        so the caller can store and queue results as they arrive instead of
        waiting for the whole platform -- on ricardo the last term is half an
        hour behind the first -- and so per-term effectiveness can be scored.

        It may return how many of those listings were actually new to the
        database, which is the only number worth logging: this scraper's own
        dedupe is within-run only, so it cannot tell a genuinely new posting
        from one committed an hour ago.

        `seconds` deliberately measures only the request, not the inter-request
        delay, which the caller already knows from config.
        """
        import time
        import logging

        logger = logging.getLogger(f"dealcourier.scrapers.{self.platform}")
        seen_ids: set[str] = set()
        results: list[RawListing] = []

        total = len(terms)
        counter_width = len(str(total))

        for i, term in enumerate(terms):
            fresh: list[RawListing] = []
            found = 0
            failure = None
            started = time.monotonic()
            try:
                listings = self.search(term)
                found = len(listings)
                for listing in listings:
                    if listing.platform_id not in seen_ids:
                        seen_ids.add(listing.platform_id)
                        # Record which term found it. Done here rather than in
                        # each search() so every scraper gets it for free, and
                        # the first term to surface a listing is the one kept.
                        listing.search_term = term
                        fresh.append(listing)
                        results.append(listing)
            except Exception as e:
                failure = e
            elapsed = time.monotonic() - started

            committed = None
            if on_term is not None:
                try:
                    committed = on_term(term, fresh, elapsed)
                except Exception as e:
                    # A failure to store must not abort the remaining terms --
                    # the rest of the platform is still worth scraping.
                    logger.error(f"on_term handler failed for '{term}': {e}")

            # Logged after on_term because only the caller knows how many
            # listings were new to the *database*. Falling back to the within-run
            # count when there is no handler is the best this class can do alone.
            new = committed if committed is not None else len(fresh)

            # Counts in fixed-width columns with the term last, so a run of 90
            # of these lines reads as a table rather than ragged prose.
            position = f"[{i + 1:>{counter_width}}/{total}]"
            if failure is not None:
                logger.warning(f"{position} {'query failed':>21}  ·  {term} — {failure}")
            else:
                logger.info(
                    f"{position} {found:>4} found, {new:>4} new  ·  {term}"
                )

            if i < total - 1:
                time.sleep(self.delay)

        return results
