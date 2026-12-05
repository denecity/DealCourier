"""immobilier.ch — Swiss agency real-estate portal.

Server-rendered HTML search pages (`/de/{offer}/{cat}/schweiz/{city}/seite-N`)
with permissive robots.txt, exact coordinates (`data-latlng`), photo
carousels (`/Medias/.../full/...`), net + Nebenkosten breakdown and a public
JSON description endpoint (`/api/objects/{id}/description`).
"""

import html
import re

from dealcourier.connectors.base import (
    Connector, Query, Sighting, parse_area, parse_price, parse_rooms,
)
from dealcourier.geo import haversine_km, nearest_postcode

BASE = "https://www.immobilier.ch"
OFFER_PATH = {"rent": "mieten", "buy": "kaufen"}
CATEGORY_PATH = {"apartment": "wohnung", "house": "haus"}
PAGE_SIZE = 24
MAX_PAGES = 2
MAX_DETAIL = 6

# German-route city slugs where immobilier.ch uses German exonyms instead of
# local names from CH.csv.
CITY_ALIASES = {
    "geneve": "genf",
    "fribourg": "freiburg",
    "neuchatel": "neuenburg",
    "sion": "sitten",
}

_CARD_START = re.compile(r'<div\b[^>]*id="filter-item-(\d+)"[^>]*>')
_CARD_LINK = re.compile(r'id="link-result-item-\d+"[^>]*href="([^"]+)"')
_LATLNG = re.compile(r'data-latlng="([0-9.-]+),([0-9.-]+)"')
_DATA_SRC = re.compile(r'(?:data-src|src)="(/Medias/[^"]+/images/[^"]+)"')
_PRICE = re.compile(r'<strong class="title"[^>]*>(.*?)</strong>', re.S)
_CHARGES = re.compile(r"\(\s*\+\s*([^)]+)\)")
_OBJ_TYPE = re.compile(r'<p class="object-type"[^>]*>(.*?)</p>', re.S)
_AFTER_OBJ_P = re.compile(r'<p class="object-type"[^>]*>.*?</p>\s*<p[^>]*>(.*?)</p>', re.S)
_SPACE = re.compile(r'<span class="space"[^>]*>(.*?)</span>', re.S)
_ROOMS_ICON = re.compile(r'<i class="icon-plan"[^>]*></i>\s*([0-9.,]+)')
_AGENCY_LINK = re.compile(r'id="link-result-agency-\d+"[^>]*href="[^"]+/([^"/]+)-\d+"')
_EMPTY_COUNT = re.compile(r'data-count="0"')
_PLZ = re.compile(r"\b(\d{4})\b")
_TAGS = re.compile(r"<[^>]+>")
_TEMPORARY = re.compile(r"\b(befristet|untermiete|zwischenmiete|sous-location|temporär)", re.I)
_FURNISHED = re.compile(r"\b(möbliert|moebliert|meublé|furnished)", re.I)
_POSTAL_SUFFIX = re.compile(
    r"\s+(?:PF(?:\s+\w+)*|Adm\s+cant|Mülligen\s+SC|CS\s+PZ|Voice\s+Pub|Versich\.?|R\s+Digest|IBRS.*|\d+)$"
)


def slugify_ascii(text: str) -> str:
    """Fold umlauts/accents to plain ASCII (`Zürich` -> `zurich`, `Dübendorf` -> `dubendorf`)."""
    table = str.maketrans({
        "ä": "a", "ö": "o", "ü": "u", "é": "e", "è": "e", "ê": "e",
        "à": "a", "â": "a", "ç": "c", "ô": "o", "î": "i", "ï": "i",
        "û": "u", "ß": "ss",
    })
    return re.sub(r"[^a-z0-9]+", "-", text.lower().translate(table)).strip("-")


def city_slug(area: dict) -> str | None:
    """Resolve an area to an immobilier.ch `/schweiz/<city>/` slug."""
    nearest = nearest_postcode(area["lat"], area["lon"], Immobilier.country)
    raw_place = nearest[1] if nearest and nearest[1] else str(area.get("label") or "").split(",")[0]
    if not raw_place:
        return None
    cleaned = _POSTAL_SUFFIX.sub("", raw_place.split("(")[0]).strip()
    cleaned = re.sub(r"\s+[A-Z]{2}$", "", cleaned).strip()
    slug = slugify_ascii(cleaned)
    return CITY_ALIASES.get(slug, slug) or None


def full_image(path: str) -> str:
    url = BASE + path if path.startswith("/") else path
    return url.replace("/NewThumbnail/", "/full/")


def clean_html(raw: str | None) -> str:
    if not raw:
        return ""
    text = re.sub(r"<br\s*/?>|</p>|</li>", "\n", raw, flags=re.I)
    text = html.unescape(_TAGS.sub("", text))
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def _parse_location(raw: str | None, lat: float | None, lon: float | None) -> tuple[str | None, str | None, str | None]:
    """'Zürich, Heerenschürlistrasse 4' -> (street, postcode, place)."""
    text = clean_html(raw)
    plz_m = _PLZ.search(text)
    postcode = plz_m.group(1) if plz_m else None
    street = place = None
    if "," in text:
        left, right = [p.strip() for p in text.split(",", 1)]
        if _PLZ.search(right) and not _PLZ.search(left):
            street = left or None
            place = _PLZ.sub("", right).strip() or None
        else:
            place = _PLZ.sub("", left).strip() or None
            street = right or None
    elif text:
        place = _PLZ.sub("", text).strip() or None

    if (postcode is None or place is None) and lat is not None and lon is not None:
        nearest = nearest_postcode(lat, lon, Immobilier.country)
        if nearest:
            postcode = postcode or nearest[0]
            place = place or nearest[1]
    return street, postcode, place


def _parse_price_fields(raw: str | None, offer: str) -> tuple[int | None, int | None, int | None]:
    """Return (gross_price, rent_net, rent_charges)."""
    text = clean_html(raw)
    if not text:
        return None, None, None
    charges_m = _CHARGES.search(text)
    if offer == "rent" and charges_m:
        net = parse_price(text[:charges_m.start()])
        charges = parse_price(charges_m.group(1))
        gross = (net + charges) if (net is not None and charges is not None) else net
        return gross, net, charges
    return parse_price(text), None, None


class Immobilier(Connector):
    name = "immobilier"
    country, currency = "CH", "CHF"
    query_types = {"area"}
    min_gap, max_per_hour = 4.0, 90

    def __init__(self, timeout: int | None = None):
        super().__init__(timeout)
        self._client.headers["Accept"] = "text/html,application/xhtml+xml"

    @staticmethod
    def _build_url(offer: str, cat_path: str, slug: str, page: int, price_max: int | None) -> str:
        px = f"&px={int(price_max * 1.1)}" if price_max else ""
        return f"{BASE}/de/{offer}/{cat_path}/schweiz/{slug}/seite-{page}?o=DateSortDesc{px}"

    def _enrich_description(self, sighting: Sighting) -> None:
        prev_error = self._error
        response = self._get(f"{BASE}/api/objects/{sighting.source_id}/description", quiet=True)
        if response is None:
            if self._error != "blocked":
                self._error = prev_error
            return
        try:
            data = response.json()
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        desc_title = clean_html(data.get("descriptionTitle"))
        desc_body = clean_html(data.get("description"))
        if desc_title:
            sighting.title = desc_title
        if desc_body:
            sighting.text = desc_body
        full_text = f"{sighting.title}\n{sighting.text}"
        sighting.attributes["is_temporary"] = bool(_TEMPORARY.search(full_text))
        sighting.attributes["is_furnished"] = bool(_FURNISHED.search(full_text))

    def _fetch(self, query: Query) -> list[Sighting]:
        area, filters = query.value, query.filters
        offer_type = filters.get("offer_type", "rent")
        offer = OFFER_PATH.get(offer_type, "mieten")
        known = filters.get("known_ids") or set()
        price_max = filters.get("price_max")
        slug = city_slug(area)
        if not slug:
            self._fail("format", f"could not resolve city slug for {area.get('label')}")
            return []
        paths = [(c, CATEGORY_PATH[c]) for c in filters.get("categories") or ["apartment"]
                 if c in CATEGORY_PATH]
        if not paths:
            return []

        results: dict[str, Sighting] = {}
        detail_budget = MAX_DETAIL
        for category, cat_path in paths:
            for page_num in range(1, MAX_PAGES + 1):
                response = self._get(self._build_url(offer, cat_path, slug, page_num, price_max))
                if response is None:
                    break
                card_count = len(_CARD_START.findall(response.text))
                parsed = self.parse_page(response.text, offer_type, category)
                if self._error:
                    return []
                unseen_in_page = False
                for s in parsed:
                    if s.source_id in known:
                        continue
                    unseen_in_page = True
                    if s.lat is not None and haversine_km(area["lat"], area["lon"], s.lat, s.lon) > area["radius_km"]:
                        continue
                    if detail_budget > 0 and (not price_max or (s.price or 0) <= price_max * 1.1):
                        self._enrich_description(s)
                        detail_budget -= 1
                    results.setdefault(s.source_id, s)
                if card_count < PAGE_SIZE or not unseen_in_page:
                    break
        return list(results.values())

    def parse_page(self, page: str, offer: str, category: str) -> list[Sighting]:
        matches = list(_CARD_START.finditer(page))
        if not matches:
            if _EMPTY_COUNT.search(page):
                return []
            self._fail("format", "no listings parsed from immobilier.ch page")
            return []
        blocks: list[str] = []
        for idx, m in enumerate(matches):
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(page)
            blk = page[m.start():end]
            if idx + 1 == len(matches):
                pag = blk.find('<div class="pagination')
                if pag != -1:
                    blk = blk[:pag]
            blocks.append(blk)
        return [s for s in (self.parse_card(b, offer, category) for b in blocks) if s]

    def parse_card(self, card: str, offer: str, category: str) -> Sighting | None:
        id_m = _CARD_START.search(card)
        if not id_m:
            return None
        source_id = id_m.group(1)

        price_m = _PRICE.search(card)
        price, rent_net, rent_charges = _parse_price_fields(price_m.group(1) if price_m else None, offer)
        if not price:
            return None

        href_m = _CARD_LINK.search(card)
        if href_m:
            href = html.unescape(href_m.group(1))
            url = href if href.startswith("https://") else BASE + href
        else:
            url = f"{BASE}/de/{OFFER_PATH[offer]}/{CATEGORY_PATH[category]}/schweiz/zurich/-{source_id}"

        lat = lon = None
        ll_m = _LATLNG.search(card)
        if ll_m:
            try:
                lat, lon = float(ll_m.group(1)), float(ll_m.group(2))
            except ValueError:
                lat = lon = None

        loc_m = _AFTER_OBJ_P.search(card)
        street, postcode, place = _parse_location(loc_m.group(1) if loc_m else None, lat, lon)
        geo_precision = ("exact" if street else "address") if (lat is not None and lon is not None) else None

        raw_imgs = list(dict.fromkeys(_DATA_SRC.findall(card)))
        images = [full_image(p) for p in raw_imgs]
        thumbnail = (BASE + raw_imgs[0]) if raw_imgs else None

        obj_m = _OBJ_TYPE.search(card)
        object_type = clean_html(obj_m.group(1)) if obj_m else None
        sp_m = _SPACE.search(card)
        area_m2 = parse_area(clean_html(sp_m.group(1))) if sp_m else None
        rm_m = _ROOMS_ICON.search(card)
        rooms = None
        if rm_m:
            try:
                val = float(rm_m.group(1).replace(",", "."))
                rooms = val if 1 <= val <= 15 else None
            except ValueError:
                rooms = None
        if rooms is None and object_type:
            rooms = parse_rooms(object_type)

        ag_m = _AGENCY_LINK.search(card)
        agency = ag_m.group(1).replace("-", " ").title() if ag_m else None

        address = ", ".join(x for x in (street, f"{postcode or ''} {place or ''}".strip()) if x) or None
        place_label = ", ".join(x for x in (street, place) if x)
        title = " · ".join(x for x in (object_type, place_label) if x) or "Immobilier.ch listing"

        return self.sighting(
            source_id=source_id, title=title, text="",
            price=price, price_period="month" if offer == "rent" else "once",
            url=url, lat=lat, lon=lon, geo_precision=geo_precision,
            postcode=postcode, place=place, address=address, images=images,
            attributes={
                "offer_type": offer, "category": category, "object_type": object_type,
                "rooms": rooms, "living_area_m2": area_m2,
                "rent_net": rent_net, "rent_charges": rent_charges,
                "seller": agency, "agency": agency, "thumbnail": thumbnail,
                "features": [],
                "source_note": "immobilier.ch",
            },
        )
