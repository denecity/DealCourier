"""tutti.ch's real-estate category.

The portals carry agency stock; tutti carries what private people post:
sublets, WG rooms, flats handed over by the outgoing tenant. There is no
structured data beyond postcode and a price string, so rooms and area come
from the text (and the evaluator fills whatever the regexes miss), and
coordinates come from geocoding at store time.

Keyword search is the only way in, so each area becomes one query per
category, e.g. "Wohnung Zürich", and anything outside the realEstate category
is dropped.
"""

import json
import re
from datetime import datetime
from urllib.parse import quote

from dealcourier.config import get_config
from dealcourier.realestate.criteria import Area, Criteria
from dealcourier.realestate.sources.base import (
    PropertySource,
    parse_area,
    parse_rent,
    parse_rooms,
)
from dealcourier.scrapers.base import BaseScraper, RawListing

CATEGORY_WORDS = {
    "rent": {"apartment": "Wohnung mieten", "house": "Haus mieten", "room": "WG Zimmer"},
    "buy": {"apartment": "Eigentumswohnung", "house": "Haus kaufen", "room": None},
}

_NEXT_DATA = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S
)
_BUY_WORDS = re.compile(r"\b(zu verkaufen|verkaufe|kaufpreis|eigentumswohnung|à vendre)\b", re.I)
_ROOM_WORDS = re.compile(r"\b(wg|wg-zimmer|zimmer in|untermiete zimmer|colocation|chambre)\b", re.I)
_HOUSE_WORDS = re.compile(r"\b(einfamilienhaus|reihenhaus|haus\b|maison|villa|chalet)", re.I)
# No trailing \b on these: German inflects them ("Befristete", "Möblierte"),
# and a word boundary after the stem would miss every inflected form.
_TEMPORARY = re.compile(r"\b(befristet|untermiete|zwischenmiete|sous-location|temporär)", re.I)
_STUDIO = re.compile(r"\b(studio|einzimmer|1-zimmer|zimmer-studio)\b", re.I)
_FURNISHED = re.compile(r"\b(möbliert|moebliert|meublé|furnished)", re.I)


def classify(text: str, price: int) -> tuple[str, str]:
    """(offer_type, category) from free text and price."""
    offer = "buy" if _BUY_WORDS.search(text) or price >= 50_000 else "rent"
    if _ROOM_WORDS.search(text):
        category = "room"
    elif _HOUSE_WORDS.search(text):
        category = "house"
    else:
        category = "apartment"
    return offer, category


class TuttiPropertySource(PropertySource):
    platform = "tutti"

    def __init__(self, timeout: int = 30):
        super().__init__(timeout)
        self.delay = get_config().tutti_delay_seconds

    def search_area(self, area: Area, criteria: Criteria, seen: set[str]) -> list[RawListing]:
        place = area.label.split(",")[0].strip()
        results: dict[str, RawListing] = {}
        for category in criteria.categories:
            words = CATEGORY_WORDS[criteria.offer_type].get(category)
            if not words:
                continue
            term = f"{words} {place}"
            response = self._get(
                f"https://www.tutti.ch/de/q/suche?query={quote(term)}&sorting=newest&lang=de"
            )
            if response is None:
                continue
            for listing in self.parse_page(response.text):
                if listing.platform_id not in seen:
                    listing.search_term = term
                    results.setdefault(listing.platform_id, listing)
        return list(results.values())

    def parse_page(self, page: str) -> list[RawListing]:
        match = _NEXT_DATA.search(page)
        if not match:
            self.logger.warning("tutti: no __NEXT_DATA__ on the search page")
            return []
        try:
            data = json.loads(match.group(1))
            edges = (data["props"]["pageProps"]["dehydratedState"]["queries"][0]
                     ["state"]["data"]["listings"]["edges"])
        except (ValueError, KeyError, IndexError, TypeError) as e:
            self.logger.warning(f"tutti: unexpected page shape ({e})")
            return []
        return [l for l in (self.parse(e.get("node") or {}) for e in edges) if l]

    def parse(self, node: dict) -> RawListing | None:
        if str((node.get("primaryCategory") or {}).get("categoryID")) != "realEstate":
            return None
        listing_id = node.get("listingID")
        title, body = BaseScraper.localized_text(node)
        price = parse_rent(node.get("formattedPrice"))
        if not listing_id or not title or not price:
            return None

        text = f"{title}\n{body}"
        offer, category = classify(text, price)
        postcode_info = node.get("postcodeInformation") or {}
        thumbnail = node.get("thumbnail") or {}
        big = (thumbnail.get("retinaRendition") or {}).get("src")
        small = (thumbnail.get("normalRendition") or {}).get("src")
        slug = (node.get("seoInformation") or {}).get("deSlug")

        listed_at = None
        if node.get("timestamp"):
            try:
                listed_at = datetime.fromisoformat(node["timestamp"].replace("Z", "+00:00"))
            except ValueError:
                pass

        return RawListing(
            platform=self.platform,
            platform_id=str(listing_id),
            title=title.strip(),
            description=body,
            category=category,
            price=price,
            url=(f"https://www.tutti.ch/de/vi/{slug}/{listing_id}" if slug
                 else f"https://www.tutti.ch/de/vi/{listing_id}"),
            image_url=small or big,
            seller_name=(node.get("sellerInfo") or {}).get("alias"),
            postcode=str(postcode_info.get("postcode") or "") or None,
            location=postcode_info.get("locationName"),
            listed_at=listed_at,
            # Title first: bodies often advertise the other flats in the
            # building ("also available: 2-room flats"), and a studio's title
            # rarely states its one room.
            rooms=(parse_rooms(title) or (1.0 if _STUDIO.search(title) else None)
                   or parse_rooms(body)),
            living_area_m2=parse_area(title) or parse_area(body),
            # tutti only exposes the cover photo at two sizes; the gallery
            # itself is not in the search response.
            image_urls=[big or small] if (big or small) else [],
            property_details={
                "offer_type": offer,
                "category": category,
                "is_temporary": bool(_TEMPORARY.search(text)),
                "is_furnished": bool(_FURNISHED.search(text)),
                "canton": (postcode_info.get("canton") or {}).get("shortName"),
                "features": [],
                "private": True,
                "source_note": "tutti classifieds, text-extracted",
            },
        )
