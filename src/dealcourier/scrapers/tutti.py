"""Tutti.ch scraper."""

import json
import logging
import re
from datetime import datetime
from urllib.parse import quote

import httpx

from dealcourier.scrapers.base import BaseScraper, RawListing

logger = logging.getLogger("dealcourier.scrapers.tutti")


class TuttiScraper(BaseScraper):
    platform = "tutti"

    def __init__(self, timeout: int = 30):
        from dealcourier.config import get_config
        cfg = get_config()
        self.timeout = timeout
        self.delay = cfg.tutti_delay_seconds
        self._client = httpx.Client(
            timeout=timeout,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                )
            },
            follow_redirects=True,
        )

    def search(self, term: str) -> list[RawListing]:
        encoded = quote(term)
        url = f"https://www.tutti.ch/de/q/suche?query={encoded}&lang=de"

        try:
            response = self._client.get(url)
            response.raise_for_status()
        except httpx.HTTPError as e:
            logger.warning(f"HTTP error for '{term}': {e}")
            return []

        return self._parse_html(response.text, term)

    def _parse_html(self, html: str, search_term: str) -> list[RawListing]:
        # Extract __NEXT_DATA__ JSON blob
        pattern = re.compile(
            r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
            re.DOTALL,
        )
        match = pattern.search(html)
        if not match:
            logger.warning("Could not find __NEXT_DATA__ in HTML")
            return []

        try:
            data = json.loads(match.group(1))
            edges = (
                data["props"]["pageProps"]["dehydratedState"]["queries"][0]["state"][
                    "data"
                ]["listings"]["edges"]
            )
        except (json.JSONDecodeError, KeyError, IndexError, TypeError) as e:
            logger.warning(f"Failed to parse __NEXT_DATA__: {e}")
            return []

        results = []
        for edge in edges:
            listing = self._parse_edge(edge, search_term)
            if listing is not None:
                results.append(listing)

        # A silently partial parse is exactly how the localization rename went
        # unnoticed: the scrape kept "working" and only the titles were empty.
        # Dropped edges are now visible in the log.
        if len(results) < len(edges):
            logger.warning(
                f"Tutti '{search_term}': parsed {len(results)} of {len(edges)} "
                f"edges -- the rest had no title or no usable price"
            )

        return results

    def _parse_edge(self, edge: dict, search_term: str) -> RawListing | None:
        node = edge.get("node", {})
        if not node:
            return None

        # Title and body live under `localization` now -- see
        # BaseScraper.localized_text. A node with neither is a schema change,
        # not a listing: dropping it keeps untitled listings out of the
        # evaluator, which cannot price what it cannot read.
        title, description = self.localized_text(node)
        if not title:
            return None

        # 0 means free ("Gratis"); None means unparseable. Free listings are
        # kept -- SearchItem.include_free decides whether they survive.
        price = self.parse_price(node.get("formattedPrice", ""))
        if price is None:
            return None

        # Extract thumbnail
        try:
            image_url = node["thumbnail"]["normalRendition"]["src"]
        except (KeyError, TypeError):
            image_url = None

        # Build URL. A fifth of listings now come back with a null deSlug; the
        # id-only form resolves fine, whereas the empty string this used to
        # produce made the listing unopenable from its notification.
        listing_id = node.get("listingID", "")
        slug = (node.get("seoInformation") or {}).get("deSlug") or ""
        url = (
            f"https://www.tutti.ch/de/vi/{slug}/{listing_id}"
            if slug
            else f"https://www.tutti.ch/de/vi/{listing_id}"
        )

        # Parse timestamp
        listed_at = None
        ts = node.get("timestamp")
        if ts:
            try:
                listed_at = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            except (ValueError, TypeError):
                pass

        postcode_info = node.get("postcodeInformation", {}) or {}

        return RawListing(
            platform="tutti",
            platform_id=str(listing_id),
            title=title,
            description=description,
            category=str(node.get("primaryCategory", {}).get("categoryID", "")),
            price=price,
            url=url,
            image_url=image_url,
            seller_name=(node.get("sellerInfo", {}) or {}).get("alias"),
            postcode=str(postcode_info.get("postcode", "")),
            location=postcode_info.get("locationName"),
            listed_at=listed_at,
        )
