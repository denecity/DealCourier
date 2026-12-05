"""immostreet.ch — SMG satellite portal carrying Homegate and ImmoScout24 inventory.

Homegate and ImmoScout24 block automated HTTP access via DataDome, whereas
immostreet.ch serves the underlying SMG feed as plain server-rendered HTML with
permissive robots.txt. Each card carries the numeric SMG listing id, direct
portal link (`homegate.ch` or `immoscout24.ch`), exact coordinates, full image
carousel, structured facts and a description snippet.
"""

import html
import json
import re

from dealcourier.connectors.base import (
    Connector, Query, Sighting, parse_area, parse_price, parse_rooms,
)
from dealcourier.geo import haversine_km, nearest_postcode

BASE = "https://www.immostreet.ch"
OFFER_PATH = {"rent": "mieten", "buy": "kaufen"}
CATEGORY_PATH = {"apartment": "wohnung", "house": "haus"}
PAGE_SIZE = 20
MAX_PAGES = 2

_ARTICLE = re.compile(r'<article\b[^>]*class="[^"]*results-item[^"]*"[^>]*>.*?</article>', re.S)
_AD_ID = re.compile(r'data-(?:ad-id|map-item)="(\d+)"')
_PORTAL_URL = re.compile(r'href="(https://www\.(?:homegate|immoscout24)\.ch/(?:mieten|kaufen)/\d+)[^"]*"')
_MAP_LOC = re.compile(r"data-map-location='([^']+)'")
_MAP_ADDR = re.compile(r'data-map-address="([^"]+)"')
_BOOKMARK = re.compile(r"data-bookmark-data='([^']+)'")
_SLIDE_IMG = re.compile(r'<div class="slide">\s*<img\b([^>]*)>', re.S)
_ATTR_SRC = re.compile(r'src="([^"]+)"')
_ATTR_ALT = re.compile(r'alt="([^"]*)"')
_TITLE = re.compile(r'<h2 class="title"[^>]*>(.*?)</h2>', re.S)
_LOCATION = re.compile(r'<div class="location"[^>]*>(.*?)</div>', re.S)
_PRICE_BOX = re.compile(r'<div class="price results-price"[^>]*>(.*?)</div>', re.S)
_ATTR_ROW = re.compile(r'<span class="key">(.*?)</span>\s*<span class="value">(.*?)</span>', re.S)
_SHORT_ITEM = re.compile(r'<li class="item[^"]*">(.*?)</li>', re.S)
_AGENCY_ALT = re.compile(r'<div class="agency"[^>]*>.*?alt="([^"]+)"', re.S)
_DESC = re.compile(r'<div class="description"[^>]*>(.*?)</div>', re.S)
_TAGS = re.compile(r"<[^>]+>")
_PLZ_PLACE = re.compile(r"\b(\d{4})\s+(.+)$")
_SWISS_FALLBACK = re.compile(r"<h1[^>]*>[^<]*(?:Schweiz|Switzerland)\s*</h1>", re.I)
_EMPTY_RESULT = re.compile(r"keine Objekte mit Ihren Suchkriterien|no-results", re.I)
_TEMPORARY = re.compile(r"\b(befristet|untermiete|zwischenmiete|sous-location|temporär)", re.I)
_FURNISHED = re.compile(r"\b(möbliert|moebliert|meublé|furnished)", re.I)
_NO_STREET = {"adresse auf anfrage", "address on request", "sur demande", "su richiesta"}
_POSTAL_SUFFIX = re.compile(
    r"\s+(?:PF(?:\s+\w+)*|Adm\s+cant|Mülligen\s+SC|CS\s+PZ|Voice\s+Pub|Versich\.?|R\s+Digest|IBRS.*|\d+)$"
)


def slugify_de(text: str) -> str:
    """Transliterate a Swiss place name into an ImmoStreet URL slug."""
    table = str.maketrans({
        "ä": "ae", "ö": "oe", "ü": "ue", "é": "e", "è": "e", "ê": "e",
        "à": "a", "â": "a", "ç": "c", "ô": "o", "î": "i", "ï": "i",
        "û": "u", "ß": "ss",
    })
    return re.sub(r"[^a-z0-9]+", "-", text.lower().translate(table)).strip("-")


def slug_candidates(area: dict) -> list[str]:
    """Place slug and postcode candidates for an area, most specific first."""
    nearest = nearest_postcode(area["lat"], area["lon"], ImmoStreet.country)
    candidates: list[str] = []
    if nearest is not None:
        plz, place = nearest
        if place:
            base = _POSTAL_SUFFIX.sub("", place.split("(")[0]).strip()
            for raw_name in (base, re.sub(r"\s+[A-Z]{2}$", "", base).strip()):
                slug = slugify_de(raw_name)
                if slug:
                    candidates.append(slug)
        if plz:
            candidates.append(str(plz))
    if not candidates and area.get("label"):
        fallback = slugify_de(str(area["label"]).split(",")[0])
        if fallback:
            candidates.append(fallback)
    return list(dict.fromkeys(candidates))


def full_size_image(url: str) -> str:
    """Drop SMG's `/tn/W/H` thumbnail suffix to recover the original image."""
    if "media2.homegate.ch" in url or "cdn.immoscout24.ch" in url:
        return re.sub(r"/tn/\d+/\d+$", "", url)
    return url


def clean_text(raw: str | None) -> str:
    if not raw:
        return ""
    text = re.sub(r"<br\s*/?>|</li>|</p>", "\n", raw, flags=re.I)
    text = html.unescape(_TAGS.sub("", text))
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def is_switzerland_fallback(page: str) -> bool:
    """Unknown `/in-<slug>` routes return 200 for whole-Switzerland results."""
    return bool(_SWISS_FALLBACK.search(page))


def is_empty_result(page: str) -> bool:
    return bool(re.search(r"<h1[^>]*>", page, re.I) and _EMPTY_RESULT.search(page))


def _parse_location(raw: str | None) -> tuple[str | None, str | None, str | None]:
    """'Neunbrunnenstrasse 11, 8050 Zürich' -> (street, postcode, place)."""
    text = clean_text(raw)
    if not text:
        return None, None, None
    parts = [p.strip() for p in text.split(",") if p.strip()]
    for idx in range(len(parts) - 1, -1, -1):
        m = _PLZ_PLACE.search(parts[idx])
        if m:
            street_parts = [p for p in parts[:idx] if p.lower() not in _NO_STREET]
            return (", ".join(street_parts) or None), m.group(1), m.group(2).strip()
    if text.lower() in _NO_STREET:
        return None, None, None
    return text, None, None


def _parse_floor(raw: str | None) -> int | None:
    text = clean_text(raw).lower()
    if not text:
        return None
    if any(k in text for k in ("eg", "erdgeschoss", "parterre", "rez")):
        return 0
    m = re.search(r"-?\d+", text)
    return int(m.group(0)) if m else None


class ImmoStreet(Connector):
    name = "immostreet"
    country, currency = "CH", "CHF"
    query_types = {"area"}
    min_gap, max_per_hour = 4.0, 90
    _slugs: dict[tuple, str] = {}

    def __init__(self, timeout: int | None = None):
        super().__init__(timeout)
        self._client.headers["Accept"] = "text/html,application/xhtml+xml"

    @staticmethod
    def _build_url(offer: str, cat_path: str, slug: str, price_max: int | None, page: int = 1) -> str:
        price_seg = f"/preis--{int(price_max * 1.1)}" if price_max else ""
        page_q = f"&pageNum={page}" if page > 1 else ""
        return f"{BASE}/de/{offer}/{cat_path}/in-{slug}{price_seg}?sort=dd{page_q}"

    def _resolve_slug(self, area: dict, offer: str, cat_path: str, price_max: int | None):
        key = (round(area["lat"], 3), round(area["lon"], 3))
        candidates = slug_candidates(area)
        known = self._slugs.get(key)
        if known:
            candidates = [known] + [c for c in candidates if c != known]
        for slug in candidates:
            response = self._get(self._build_url(offer, cat_path, slug, price_max), quiet=True)
            if response is None:
                if self._error:
                    break
                continue
            if is_switzerland_fallback(response.text):
                continue
            self._slugs[key] = slug
            return slug, response
        return None, None

    def _fetch(self, query: Query) -> list[Sighting]:
        area, filters = query.value, query.filters
        offer_type = filters.get("offer_type", "rent")
        offer = OFFER_PATH.get(offer_type, "mieten")
        known = filters.get("known_ids") or set()
        price_max = filters.get("price_max")
        paths = [(c, CATEGORY_PATH[c]) for c in filters.get("categories") or ["apartment"]
                 if c in CATEGORY_PATH]
        if not paths:
            return []
        slug, first = self._resolve_slug(area, offer, paths[0][1], price_max)
        if not slug:
            if not self._error:
                self._fail("format", f"no page found for {area.get('label')} (tried "
                           f"{', '.join(slug_candidates(area))})")
            return []

        results: dict[str, Sighting] = {}
        for index, (category, cat_path) in enumerate(paths):
            for page_num in range(1, MAX_PAGES + 1):
                response = first if (index == 0 and page_num == 1) else self._get(
                    self._build_url(offer, cat_path, slug, price_max, page_num))
                if response is None:
                    break
                articles = _ARTICLE.findall(response.text)
                parsed = self.parse_page(response.text, offer_type, category)
                if self._error:
                    return []
                unseen_in_page = False
                for s in parsed:
                    if s.source_id in known:
                        continue
                    unseen_in_page = True
                    if s.lat is None or haversine_km(area["lat"], area["lon"], s.lat, s.lon) <= area["radius_km"]:
                        results.setdefault(s.source_id, s)
                if len(articles) < PAGE_SIZE or not unseen_in_page:
                    break
        return list(results.values())

    def parse_page(self, page: str, offer: str, category: str) -> list[Sighting]:
        articles = _ARTICLE.findall(page)
        if not articles:
            if is_empty_result(page):
                return []
            self._fail("format", "no listings parsed from immostreet page")
            return []
        return [s for s in (self.parse_article(a, offer, category) for a in articles) if s]

    def parse_article(self, article: str, offer: str, category: str) -> Sighting | None:
        chunk = article.split('<div class="-result-item-share', 1)[0]
        ad_m = _AD_ID.search(chunk)
        if not ad_m:
            return None
        source_id = ad_m.group(1)

        bookmark: dict = {}
        bm_m = _BOOKMARK.search(chunk)
        if bm_m:
            try:
                bookmark = json.loads(html.unescape(bm_m.group(1)))
            except ValueError:
                bookmark = {}

        url_m = _PORTAL_URL.search(chunk)
        if url_m:
            url = url_m.group(1)
        else:
            raw_link = str(bookmark.get("link") or "").removeprefix("href:").split("?", 1)[0]
            url = raw_link if raw_link.startswith("https://") else f"https://www.homegate.ch/{OFFER_PATH[offer]}/{source_id}"
        via = "immoscout24" if "immoscout24.ch" in url else "homegate"

        price = None
        if bookmark.get("price"):
            try:
                val = int(round(float(bookmark["price"])))
                price = val if val > 0 else None
            except (TypeError, ValueError):
                price = None
        if price is None:
            pb = _PRICE_BOX.search(chunk)
            price = parse_price(clean_text(pb.group(1))) if pb else None
        if not price:
            return None

        lat = lon = None
        loc_m = _MAP_LOC.search(chunk)
        if loc_m:
            try:
                coords = json.loads(html.unescape(loc_m.group(1)))
                lat, lon = float(coords["lat"]), float(coords["lng"])
            except (ValueError, KeyError, TypeError):
                lat = lon = None

        loc_div = _LOCATION.search(chunk)
        street, postcode, place = _parse_location(loc_div.group(1) if loc_div else None)
        postcode = postcode or (str(bookmark["zip"]).strip() if bookmark.get("zip") else None)
        place = place or (str(bookmark["city"]).strip() if bookmark.get("city") else None)
        addr_attr = (_MAP_ADDR.search(chunk).group(1).lower() == "true") if _MAP_ADDR.search(chunk) else False
        geo_precision = ("exact" if (addr_attr and street) else "address") if (lat is not None and lon is not None) else None

        slide_srcs: list[str] = []
        slide_alts: list[str] = []
        for attrs in _SLIDE_IMG.findall(chunk):
            src_m = _ATTR_SRC.search(attrs)
            if src_m and src_m.group(1).startswith("https://"):
                slide_srcs.append(src_m.group(1))
            alt_m = _ATTR_ALT.search(attrs)
            if alt_m and alt_m.group(1).strip():
                slide_alts.append(html.unescape(alt_m.group(1)).strip())

        images = list(dict.fromkeys(full_size_image(u) for u in slide_srcs))
        bm_thumb = str(bookmark.get("thumbnail") or "").removeprefix("src:").strip()
        if not images and bm_thumb.startswith("https://"):
            images = [full_size_image(bm_thumb)]
        thumbnail = slide_srcs[0] if slide_srcs else (bm_thumb if bm_thumb.startswith("https://") else None)

        raw_title = None
        if slide_alts:
            raw_title = re.sub(r"\s+\d+$", "", slide_alts[0]).strip()
        if not raw_title:
            tm = _TITLE.search(chunk)
            if tm:
                raw_title = clean_text(tm.group(1)).rstrip("….").strip()
        if not raw_title and bookmark.get("headline"):
            raw_title = str(bookmark["headline"]).strip()
        title = raw_title or "ImmoStreet listing"

        dm = _DESC.search(chunk)
        text = clean_text(dm.group(1)) if dm else ""

        kv = {clean_text(k).lower(): clean_text(v) for k, v in _ATTR_ROW.findall(chunk)}
        short_text = " ".join(clean_text(x) for x in _SHORT_ITEM.findall(chunk))
        rooms = parse_rooms(f"{kv.get('zimmer', '')} Zimmer") if kv.get("zimmer") else None
        if rooms is None:
            rooms = parse_rooms(short_text) or parse_rooms(f"{title}\n{text}")
        area_m2 = parse_area(kv.get("wohnfläche", "")) or parse_area(short_text) or parse_area(f"{title}\n{text}")
        floor = _parse_floor(kv.get("etage") or kv.get("stockwerk"))
        available_from = kv.get("verfügbar ab") or None
        object_type = kv.get("objekttyp") or None
        ag_m = _AGENCY_ALT.search(chunk)
        agency = html.unescape(ag_m.group(1)).strip() if ag_m else None

        full_text = f"{title}\n{text}"
        address = ", ".join(x for x in (street, f"{postcode or ''} {place or ''}".strip()) if x) or None

        return self.sighting(
            source_id=source_id, title=title, text=text,
            price=price, price_period="month" if offer == "rent" else "once",
            url=url, lat=lat, lon=lon, geo_precision=geo_precision,
            postcode=postcode, place=place, address=address, images=images,
            attributes={
                "offer_type": offer, "category": category, "object_type": object_type,
                "rooms": rooms, "living_area_m2": area_m2, "floor": floor,
                "available_from": available_from,
                "seller": agency, "agency": agency, "thumbnail": thumbnail,
                "via": via,
                "smg_id": source_id if source_id.isdigit() else None,
                "is_temporary": bool(_TEMPORARY.search(full_text)),
                "is_furnished": bool(_FURNISHED.search(full_text)),
                "features": [],
                "source_note": f"immostreet ({via})",
            },
        )
