"""kleinanzeigen.de keyword search (Germany).

No public API. The search page is an Astro site that serialises its result
list into the props of one `<astro-island>` (the impression tracker), so the
listings are read from there rather than from the Tailwind markup around
them. Astro encodes each value as `[type, value]`: 0 plain, 1 array.

Only what robots.txt allows is fetched: `/s-<term>/k0`, page one, sorted by
the site's default (newest). Radius, price, sort and paging paths are
disallowed, so filtering happens in the pipeline instead -- the location
gate rejects far-away listings before the model is paid for. The previews
carry a shortened description; detail pages are not fetched.
"""

import html
import json
import re
from datetime import timedelta
from urllib.parse import quote

from dealcourier.connectors.base import Connector, Query, Sighting, parse_price
from dealcourier.timeutil import utc_now

SITE = "https://www.kleinanzeigen.de"
_ISLAND = re.compile(r"<astro-island([^>]*resultAds[^>]*)>")
_PROPS = re.compile(r'props="([^"]*)"')
# Wanted ads ("Suche: ThinkPad X1", "X1 Carbon gesucht") are listed among
# the offers, often priced "Zu verschenken", which would read as a free item.
# The ad-type filter that would drop them is disallowed by robots.txt.
_WANTED = re.compile(r"^\W*(suche|kaufe|ankauf)\b|\bgesucht\b", re.I)
_DATE = re.compile(r"(\d{2})\.(\d{2})\.(\d{4})")


def astro(value):
    """Decode Astro's serialised props: [0, x] is x, [1, [...]] a list, a
    bare [0] undefined; an object's values are encoded the same way."""
    if isinstance(value, dict):
        return {k: astro(v) for k, v in value.items()}
    if not (isinstance(value, list) and 1 <= len(value) <= 2 and isinstance(value[0], int)):
        return value
    inner = value[1] if len(value) == 2 else None
    if value[0] == 1 and isinstance(inner, list):
        return [astro(v) for v in inner]
    return astro(inner) if isinstance(inner, dict) else inner


def result_ads(page: str) -> list[dict] | None:
    """The ad previews on a search page, [] for no results, None if the page
    has neither (a changed layout)."""
    match = _ISLAND.search(page)
    if match:
        props = _PROPS.search(match.group(1))
        if props:
            ads = astro(json.loads(html.unescape(props.group(1)))).get("resultAds")
            if isinstance(ads, list):
                return [a.get("organicAdPreview") for a in ads
                        if isinstance(a, dict) and a.get("organicAdPreview")]
    return [] if 'id="srp-breadcrumb-summary"' in page and "empty-result" in page else None


def listed_at(text: str | None) -> str | None:
    """'Heute, 00:19', 'Gestern, 21:03', '29.09.2026' -> ISO date(time), local
    time as stated (the site gives no zone)."""
    text = (text or "").strip()
    today = utc_now().date()
    for word, days in (("Heute", 0), ("Gestern", 1)):
        if text.startswith(word):
            clock = text.split(",")[-1].strip()
            return f"{(today - timedelta(days=days)).isoformat()}T{clock}" if ":" in clock else None
    match = _DATE.search(text)
    return f"{match.group(3)}-{match.group(2)}-{match.group(1)}" if match else None


class Kleinanzeigen(Connector):
    name = "kleinanzeigen"
    country, currency = "DE", "EUR"
    query_types = {"text"}
    # A large site that blocks IPs it finds too eager: well below what it
    # would tolerate, one page per query.
    min_gap, max_per_hour = 15.0, 120

    def __init__(self, timeout: int | None = None):
        super().__init__(timeout)
        self._client.headers.update({"Accept-Language": "de-DE,de;q=0.9,en;q=0.8"})

    def _fetch(self, query: Query) -> list[Sighting]:
        term = query.value["term"]
        slug = "-".join(term.lower().split())
        response = self._get(f"{SITE}/s-{quote(slug)}/k0")
        if response is None:
            return []
        ads = result_ads(response.text)
        if ads is None:
            self._fail("format", f"no result list on the search page for '{term}'")
            return []
        found = {}
        for ad in ads:
            s = self.parse(ad)
            if s:
                found.setdefault(s.source_id, s)
        return list(found.values())

    def parse(self, ad: dict) -> Sighting | None:
        ad_id, title = ad.get("id"), html.unescape(ad.get("title") or "").strip()
        link = ad.get("seoLink") or ""
        if not ad_id or not title or not link.startswith("/") or _WANTED.search(title):
            return None
        raw = html.unescape(ad.get("price") or "")
        # German thousands separator: "1.990 €". No cents are ever shown.
        price = parse_price(raw.replace(".", ""))
        location = str(ad.get("locationName") or "").strip()
        is_postcode = location.isdigit() and len(location) == 5
        images = [i.get("xLargeUrl") or i.get("adTableThumbnailLargeUrl") for i in ad.get("imageList") or []]
        return self.sighting(
            source_id=str(ad_id), title=title, url=SITE + link, price=price,
            text=html.unescape(ad.get("description") or ""),
            postcode=location if is_postcode else None,
            place=ad.get("parentLocationName") or (None if is_postcode else location or None),
            images=[u for u in images if u and u.startswith("https://")],
            attributes={
                "negotiable": "VB" in raw.split(),
                "commercial": ad.get("posterType") == "COMMERCIAL",
                "shipping": ad.get("shippingAvailableValue") == "Versand möglich",
                "buy_now": bool(ad.get("buyNowEnabled")),
                "top_ad": bool(ad.get("topAd")),
                "seller": (ad.get("storeLink") or {}).get("displayText") or None,
                "listed_at": listed_at(ad.get("sortingDate")),
            },
        )
