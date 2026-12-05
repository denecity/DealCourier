"""ricardo.ch through its public JSON search API."""

from urllib.parse import quote

from dealcourier.connectors.base import Connector, Query, Sighting, auction_end

API_URL = "https://www.ricardo.ch/api/mfa/search"


def _to_int(value) -> int | None:
    try:
        return int(float(value)) if value is not None else None
    except (ValueError, TypeError):
        return None


class Ricardo(Connector):
    name = "ricardo"
    country, currency = "CH", "CHF"
    query_types = {"text"}
    # Rate-limits aggressively: 30 s apart, and no more than v1's ~90 an hour.
    min_gap, max_per_hour = 30.0, 90

    def __init__(self, timeout: int | None = None):
        super().__init__(timeout)
        self._client.headers.update({"Accept": "application/json", "Referer": "https://www.ricardo.ch/"})

    def _fetch(self, query: Query) -> list[Sighting]:
        term = query.value["term"]
        response = self._get(f"{API_URL}/{quote(term)}")
        if response is None:
            return []
        articles = response.json().get("articles")
        if not isinstance(articles, list):
            self._fail("format", f"no articles array in the response for '{term}'")
            return []
        stats = {"ending_too_far_out": 0}
        results = [s for s in (self.parse(a, stats) for a in articles) if s]
        if stats["ending_too_far_out"]:
            self.logger.info(f"ricardo '{term}': skipped {stats['ending_too_far_out']} auctions "
                             "ending too far out (ricardo_auction_max_hours)")
        return results

    def parse(self, article: dict, stats: dict) -> Sighting | None:
        article_id = str(article.get("id") or "")
        title = article.get("title")
        if not article_id or not title:
            return None

        # A listing can be an auction, a Sofortkauf, or BOTH. Both flags are
        # kept so a pure auction (bid only, has a deadline) can be told from a
        # hybrid you could buy outright right now.
        is_auction = bool(article.get("hasAuction"))
        has_buy_now = bool(article.get("hasBuyNow"))
        end, keep = auction_end(article.get("endDate") if is_auction else None,
                                has_buy_now or not is_auction)
        if not keep:
            stats["ending_too_far_out"] += end is not None
            return None

        # A buy-now price is what you would pay; a bid is only the current
        # bid and will rise. Prefer buy-now whenever there is one.
        price = _to_int(article.get("buyNowPrice")) if has_buy_now else None
        if price is None:
            price = _to_int(article.get("bidPrice"))
        if price is None or price < 0:
            return None

        shipping = article.get("shipping")
        ship = shipping[0] if isinstance(shipping, list) and shipping else {}
        return self.sighting(
            source_id=article_id, title=title, price=price,
            url=f"https://www.ricardo.ch/de/a/{article_id}",
            postcode=str(ship["zipCode"]) if ship.get("zipCode") else None,
            place=ship.get("city") or None,
            images=[article["image"]] if article.get("image") else [],
            attributes={
                "seller": str(article["sellerId"]) if article.get("sellerId") else None,
                "has_buy_now": has_buy_now,
                # Naive UTC, like every timestamp the database holds.
                "auction_end_at": end.isoformat() if end else None,
            },
        )
