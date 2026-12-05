"""eBay through the official Browse API (item_summary/search).

eBay forbids scraping its pages, so this needs an application keyset from
developer.ebay.com (client id + secret); without one the connector is off.
An application token (client credentials, two hours) is fetched and renewed
here. The default limit is 5,000 calls a day, hence the hourly cap.

`ebay_marketplace` picks the site whose prices and currency are shown
(EBAY_CH: CHF); results are limited to items that ship to that marketplace's
country. eBay is international, so each sighting carries the item's own
country and currency. Item postcodes come back anonymised ("80***"), so a
listing is placed by its city when eBay gives one, otherwise not at all.
"""

import time
from urllib.parse import urlencode

from dealcourier.config import get_config
from dealcourier.connectors.base import Connector, Query, Sighting, auction_end

API = "https://api.ebay.com"
SCOPE = "https://api.ebay.com/oauth/api_scope"


def _amount(value: dict | None) -> int | None:
    try:
        return round(float((value or {})["value"]))
    except (KeyError, TypeError, ValueError):
        return None


class Ebay(Connector):
    name = "ebay"
    query_types = {"text"}
    min_gap, max_per_hour = 5.0, 180

    @classmethod
    def configured(cls) -> bool:
        cfg = get_config()
        return bool(cfg.ebay_client_id and cfg.ebay_client_secret)

    def __init__(self, timeout: int | None = None):
        super().__init__(timeout)
        cfg = get_config()
        self.marketplace = (cfg.ebay_marketplace or "EBAY_CH").upper()
        self.ship_to = self.marketplace.removeprefix("EBAY_")
        self._token: str | None = None
        self._token_until = 0.0

    def _authorise(self) -> bool:
        if self._token and time.monotonic() < self._token_until:
            return True
        cfg = get_config()
        if not self.configured():
            self._fail("auth", "no eBay client id / secret configured")
            return False
        r = self._request("POST", f"{API}/identity/v1/oauth2/token",
                          auth=(cfg.ebay_client_id, cfg.ebay_client_secret),
                          data={"grant_type": "client_credentials", "scope": SCOPE})
        if r is None:
            return False
        body = r.json()
        self._token = body["access_token"]
        # Renewed a minute early, so a query never goes out on a dying token.
        self._token_until = time.monotonic() + float(body.get("expires_in", 7200)) - 60
        return True

    def _fetch(self, query: Query) -> list[Sighting]:
        if not self._authorise():
            return []
        term = query.value["term"]
        params = {
            "q": term, "limit": 50, "sort": "newlyListed",
            # Without buyingOptions only buy-now listings come back.
            "filter": f"buyingOptions:{{FIXED_PRICE|AUCTION|BEST_OFFER}},deliveryCountry:{self.ship_to}",
        }
        response = self._get(f"{API}/buy/browse/v1/item_summary/search?{urlencode(params)}", headers={
            "Authorization": f"Bearer {self._token}",
            "X-EBAY-C-MARKETPLACE-ID": self.marketplace,
            "X-EBAY-C-ENDUSERCTX": f"contextualLocation=country%3D{self.ship_to}",
        })
        if response is None:
            if self._error == "auth":
                self._token = None
            return []
        body = response.json()
        items = body.get("itemSummaries", [] if body.get("total") == 0 else None)
        if not isinstance(items, list):
            self._fail("format", f"no itemSummaries in the response for '{term}'")
            return []
        found = {}
        for item in items:
            s = self.parse(item)
            if s:
                found.setdefault(s.source_id, s)
        return list(found.values())

    def parse(self, item: dict) -> Sighting | None:
        item_id = item.get("legacyItemId") or item.get("itemId")
        title, url = (item.get("title") or "").strip(), item.get("itemWebUrl") or ""
        if not item_id or not title or not url.startswith("https://"):
            return None
        options = item.get("buyingOptions") or []
        has_buy_now = "FIXED_PRICE" in options
        end, keep = auction_end(item.get("itemEndDate") if "AUCTION" in options else None,
                                has_buy_now or "AUCTION" not in options)
        if not keep:
            return None
        # A buy-now price is what you would pay; a pure auction's is the
        # current bid, which will rise.
        amount = item.get("price") if has_buy_now else item.get("currentBidPrice") or item.get("price")
        price = _amount(amount)
        if price is None:
            return None
        where = item.get("itemLocation") or {}
        postcode = str(where.get("postalCode") or "")
        ship = next((o.get("shippingCost") for o in item.get("shippingOptions") or []
                     if o.get("shippingCost")), None)
        seller = item.get("seller") or {}
        images = [(item.get("image") or {}).get("imageUrl")]
        images += [i.get("imageUrl") for i in item.get("additionalImages") or []]
        return Sighting(
            source=self.name, source_id=str(item_id), title=title, url=url, price=price,
            currency=(amount or {}).get("currency") or "",
            country=where.get("country") or None,
            text=item.get("shortDescription") or "",
            postcode=postcode if postcode and "*" not in postcode else None,
            place=where.get("city") or None,
            images=[u for u in dict.fromkeys(images) if u and u.startswith("https://")],
            attributes={
                "condition": item.get("condition"),
                "has_buy_now": has_buy_now,
                "best_offer": "BEST_OFFER" in options,
                "auction_end_at": end.isoformat() if end else None,
                "bids": item.get("bidCount"),
                "shipping_cost": _amount(ship),
                "seller": seller.get("username"),
                "seller_feedback": seller.get("feedbackPercentage"),
                "commercial": seller.get("sellerAccountType") == "BUSINESS",
                "listed_at": item.get("itemCreationDate"),
            },
        )
