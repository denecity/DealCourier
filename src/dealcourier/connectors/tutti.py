"""tutti.ch and anibis.ch: one classifieds platform behind two sites.

Both are Next.js pages carrying the search result as `__NEXT_DATA__`, with the
same GraphQL listing nodes. Goods are a `text` query (the term). Homes are an
`area` query: tutti has no structured property search, so an area becomes one
keyword query per category ("Wohnung mieten Zürich") and anything outside the
realEstate category is dropped. Those listings are what private people post
-- sublets, WG rooms, flats handed over by the outgoing tenant -- with nothing
beyond a postcode and a price string, so rooms and area come from the text.

Anibis keyword search does not work server-side: the page always returns the
latest listings whatever the query (filtering happens client-side behind
Cloudflare). Its results are therefore not filtered by the term.
"""

import json
import re
from urllib.parse import quote

from dealcourier.connectors.base import (
    Connector, Query, Sighting, classify, iso, parse_area, parse_price, parse_rooms,
)

CATEGORY_WORDS = {
    "rent": {"apartment": "Wohnung mieten", "house": "Haus mieten", "room": "WG Zimmer"},
    "buy": {"apartment": "Eigentumswohnung", "house": "Haus kaufen", "room": None},
}

_NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)
# No trailing \b on these: German inflects them ("Befristete", "Möblierte"),
# and a word boundary after the stem would miss every inflected form.
_TEMPORARY = re.compile(r"\b(befristet|untermiete|zwischenmiete|sous-location|temporär)", re.I)
_STUDIO = re.compile(r"\b(studio|einzimmer|1-zimmer|zimmer-studio)\b", re.I)
_FURNISHED = re.compile(r"\b(möbliert|moebliert|meublé|furnished)", re.I)


def localized_text(node: dict) -> tuple[str, str]:
    """(title, body) of a listing node.

    Both sites moved these into a nested `localization` object, anibis first
    and tutti some weeks later. The old top-level keys are still read, so a
    rollback on their side cannot break us a second time.
    """
    localization = node.get("localization") or {}
    return (localization.get("title") or node.get("title") or "",
            localization.get("body") or node.get("body") or "")


def edges(page: str) -> list[dict] | None:
    """Listing edges from a search page; None if the page has none at all."""
    match = _NEXT_DATA.search(page)
    if not match:
        return None
    props = json.loads(match.group(1)).get("props", {}).get("pageProps", {})
    for query in (props.get("dehydratedState") or {}).get("queries", []):
        listings = ((query.get("state") or {}).get("data") or {}).get("listings")
        if isinstance(listings, dict) and isinstance(listings.get("edges"), list):
            return listings["edges"]
    listings = props.get("listings")
    if isinstance(listings, dict) and isinstance(listings.get("edges"), list):
        return listings["edges"]
    return None


class Tutti(Connector):
    name = "tutti"
    country, currency = "CH", "CHF"
    site = "https://www.tutti.ch"
    query_types = {"text", "area"}
    min_gap, max_per_hour = 2.0, 360

    def search_url(self, term: str, newest: bool = False) -> str:
        return (f"{self.site}/de/q/suche?query={quote(term)}"
                + ("&sorting=newest" if newest else "") + "&lang=de")

    def _fetch(self, query: Query) -> list[Sighting]:
        if query.type == "text":
            return self._search(query.value["term"])
        place = query.value["label"].split(",")[0].strip()
        offer = query.filters.get("offer_type", "rent")
        known = query.filters.get("known_ids") or set()
        found: dict[str, Sighting] = {}
        for category in query.filters.get("categories") or ["apartment"]:
            words = CATEGORY_WORDS[offer].get(category)
            if words:
                for s in self._search(f"{words} {place}", newest=True):
                    if "offer_type" in s.attributes and s.source_id not in known:
                        found.setdefault(s.source_id, s)
        return list(found.values())

    def _search(self, term: str, newest: bool = False) -> list[Sighting]:
        response = self._get(self.search_url(term, newest))
        if response is None:
            return []
        nodes = edges(response.text)
        if nodes is None:
            self._fail("format", f"no listings on the search page for '{term}'")
            return []
        parsed = [s for s in (self.parse((e or {}).get("node") or {}) for e in nodes) if s]
        # A silently partial parse is how the localization rename went
        # unnoticed: the scrape kept "working" and only the titles were empty.
        if len(parsed) < len(nodes):
            self.logger.warning(f"{self.name} '{term}': parsed {len(parsed)} of {len(nodes)} "
                                f"edges -- the rest had no title or no usable price")
        return parsed

    def parse(self, node: dict) -> Sighting | None:
        listing_id = node.get("listingID")
        title, body = localized_text(node)
        # A node without a title is a schema change, not a listing: the
        # evaluator cannot price what it cannot read.
        price = parse_price(node.get("formattedPrice"))
        if not listing_id or not title or price is None:
            return None
        slug = (node.get("seoInformation") or {}).get("deSlug")
        thumbnail = node.get("thumbnail") or {}
        small = (thumbnail.get("normalRendition") or {}).get("src")
        big = (thumbnail.get("retinaRendition") or {}).get("src")
        postcode_info = node.get("postcodeInformation") or {}
        postcode = str(postcode_info.get("postcode") or "")
        category = str((node.get("primaryCategory") or {}).get("categoryID") or "")
        attributes = {
            "category": category,
            "seller": (node.get("sellerInfo") or {}).get("alias"),
            "listed_at": iso(node.get("timestamp")),
            "thumbnail": small,
        }
        sighting = self.sighting(
            source_id=str(listing_id), title=title.strip(), text=body, price=price,
            # A null deSlug is common; the id-only form resolves fine.
            url=f"{self.site}/de/vi/{slug}/{listing_id}" if slug else f"{self.site}/de/vi/{listing_id}",
            postcode=postcode if postcode.strip("0") else None,  # anibis sends 0 for none
            place=postcode_info.get("locationName"),
            images=[big or small] if (big or small) else [],
            attributes=attributes,
        )
        if category == "realEstate":
            if not price:
                return None
            text = f"{title}\n{body}"
            offer, home = classify(text, price)
            sighting.price_period = "month" if offer == "rent" else "once"
            attributes.update({
                "offer_type": offer, "category": home,
                # Title first: bodies often advertise the other flats in the
                # building, and a studio's title rarely states its one room.
                "rooms": parse_rooms(title) or (1.0 if _STUDIO.search(title) else None) or parse_rooms(body),
                "living_area_m2": parse_area(title) or parse_area(body),
                "is_temporary": bool(_TEMPORARY.search(text)),
                "is_furnished": bool(_FURNISHED.search(text)),
                "canton": (postcode_info.get("canton") or {}).get("shortName"),
                "features": [], "private": True,
                "source_note": "tutti classifieds, text-extracted",
            })
        return sighting


class Anibis(Tutti):
    name = "anibis"
    site = "https://www.anibis.ch"
    query_types = {"text"}

    def search_url(self, term: str, newest: bool = False) -> str:
        return f"{self.site}/de/q/{quote(term)}"
