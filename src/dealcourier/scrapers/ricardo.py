"""Ricardo.ch scraper using their public JSON search API."""

import logging
from datetime import datetime, timezone
from urllib.parse import quote

import httpx

from dealcourier.scrapers.base import BaseScraper, RawListing

logger = logging.getLogger("dealcourier.scrapers.ricardo")

RICARDO_API_URL = "https://www.ricardo.ch/api/mfa/search"


def _to_int(value) -> int | None:
    """Coerce a Ricardo price field to int, or None if absent/unparseable."""
    if value is None:
        return None
    try:
        return int(float(value))
    except (ValueError, TypeError):
        return None


class RicardoScraper(BaseScraper):
    platform = "ricardo"

    def __init__(self, timeout: int = 30):
        from dealcourier.config import get_config
        cfg = get_config()
        self.timeout = timeout
        self.delay = cfg.ricardo_delay_seconds
        self.max_terms = cfg.ricardo_max_terms
        self.auction_min_hours = cfg.ricardo_auction_min_hours
        self._client = httpx.Client(
            timeout=timeout,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                "Accept": "application/json",
                "Accept-Language": "de-CH,de;q=0.9",
                "Referer": "https://www.ricardo.ch/",
            },
            follow_redirects=True,
        )

    def search(self, term: str) -> list[RawListing]:
        encoded = quote(term)
        url = f"{RICARDO_API_URL}/{encoded}"

        try:
            response = self._client.get(url)
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPError as e:
            logger.warning(f"Ricardo API error for '{term}': {e}")
            return []
        except Exception as e:
            logger.warning(f"Ricardo parse error for '{term}': {e}")
            return []

        articles = data.get("articles", [])
        if not isinstance(articles, list):
            logger.warning(f"No articles array in Ricardo response for '{term}'")
            return []

        results = []
        stats = {"ending_too_soon": 0}
        for article in articles:
            listing = self._parse_article(article, stats)
            if listing is not None:
                results.append(listing)

        if stats["ending_too_soon"]:
            logger.info(
                f"Ricardo '{term}': skipped {stats['ending_too_soon']} auctions "
                f"ending within {self.auction_min_hours}h"
            )

        return results

    def _parse_article(self, article: dict, stats: dict) -> RawListing | None:
        try:
            article_id = str(article.get("id", ""))
            if not article_id:
                return None

            title = article.get("title", "")
            if not title:
                return None

            # A Ricardo listing can be an auction, a Sofortkauf, or BOTH.
            # Both flags are recorded so downstream filters can tell a pure
            # auction (bid only, has a deadline) from a hybrid you could buy
            # outright right now.
            is_auction = bool(article.get("hasAuction", False))
            has_buy_now = bool(article.get("hasBuyNow", False))

            auction_end_at: datetime | None = None

            if is_auction:
                end_date_str = article.get("endDate")
                parsed_end: datetime | None = None
                if end_date_str:
                    try:
                        parsed_end = datetime.fromisoformat(
                            end_date_str.replace("Z", "+00:00")
                        )
                    except (ValueError, TypeError):
                        parsed_end = None

                # Register long-running auctions -- one ending in three weeks is
                # exactly what we want on the radar early -- but drop those
                # ending too soon to realistically act on. A hybrid is exempt:
                # its buy-now price stays available regardless of the auction.
                if not has_buy_now:
                    if parsed_end is None:
                        return None
                    now = datetime.now(timezone.utc)
                    hours_left = (parsed_end - now).total_seconds() / 3600
                    if hours_left < self.auction_min_hours:
                        stats["ending_too_soon"] += 1
                        return None

                if parsed_end is not None:
                    # Store as naive UTC (DB column is DATETIME without tz)
                    auction_end_at = parsed_end.astimezone(timezone.utc).replace(tzinfo=None)

            # Price semantics differ by kind, and this matters for valuation:
            # a buy-now price is what you'd actually pay, whereas a bid price is
            # only the *current* bid and will rise. Prefer buyNowPrice whenever
            # the listing has one -- including hybrids.
            price = _to_int(article.get("buyNowPrice")) if has_buy_now else None
            if price is None:
                price = _to_int(article.get("bidPrice"))
            if price is None or price < 0:
                return None

            # Image
            image_url = article.get("image")

            # Location from shipping info
            location = None
            postcode = None
            shipping = article.get("shipping")
            if isinstance(shipping, list) and shipping:
                ship = shipping[0]
                location = ship.get("city", "")
                postcode = str(ship.get("zipCode", "")) if ship.get("zipCode") else None

            # Build URL
            url = f"https://www.ricardo.ch/de/a/{article_id}"

            # Seller
            seller_id = article.get("sellerId")
            seller_name = str(seller_id) if seller_id else None

            return RawListing(
                platform="ricardo",
                platform_id=article_id,
                title=title,
                description="",
                price=price,
                url=url,
                image_url=image_url,
                seller_name=seller_name,
                postcode=postcode,
                location=location or None,
                auction_end_at=auction_end_at,
                has_buy_now=has_buy_now,
            )
        except Exception as e:
            logger.debug(f"Failed to parse Ricardo article: {e}")
            return None
