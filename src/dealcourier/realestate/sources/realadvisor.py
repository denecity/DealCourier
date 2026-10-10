"""realadvisor.ch, a Swiss real-estate aggregator.

Worth having because it republishes inventory from the portals that block
automated access (Homegate and ImmoScout24 images live under `IDX/smg/` in its
bucket), with coordinates, rooms, area and the full photo list.

The search page is a Next.js server render. Listing records are JSON objects
inside the React Server Components stream (`self.__next_f.push([1, "..."])`),
24 per page, newest first -- so polling page 1 each cycle sees everything new
as long as an area gets fewer than 24 new listings per interval. Keep areas
city-sized or smaller for busy regions.

Two quirks:
* Long text fields are references like "$72" to a separate stream row
  `72:T<hex byte length>,<text>`; `_resolve` follows them.
* The listing's own URL is not in its JSON, only in the rendered card. Each
  card's image is an imgproxy URL whose last path segment is the base64 of the
  original storage URL -- the same `file_name` the JSON carries -- so the two
  are joined on that.
"""

import base64
import html
import json
import re
from datetime import datetime

from dealcourier.config import get_config
from dealcourier.distance import haversine_km, nearest_postcode
from dealcourier.realestate.criteria import Area, Criteria
from dealcourier.realestate.sources.base import PropertySource
from dealcourier.scrapers.base import RawListing

BASE = "https://realadvisor.ch"
IMGPROXY = "https://img.realadvisor.ch/_/rs:fill:{w}:{h}:1:0/q:60/"
CATEGORY_PATH = {"apartment": "wohnung", "house": "haus", "room": "wg-zimmer"}
OFFER_PATH = {"rent": "mieten", "buy": "kaufen"}

_PUSH = re.compile(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)', re.S)
_CARD = re.compile(r'href="(/de/(?:mieten|kaufen)/[a-z-]+/[^"]+)"')
_IMG = re.compile(r'https://img\.realadvisor\.ch/_/[^"\s,]*?/([A-Za-z0-9_-]{40,})')
_TAGS = re.compile(r"<[^>]+>")
_LISTING = re.compile(r'\{"listing":\s*\{"id"')


def slugify(text: str) -> str:
    table = str.maketrans({"ä": "a", "ö": "o", "ü": "u", "é": "e", "è": "e",
                           "ê": "e", "à": "a", "â": "a", "ç": "c", "ô": "o",
                           "î": "i", "ï": "i", "û": "u", "ß": "ss"})
    text = text.lower().translate(table)
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def area_slug(area: Area) -> str | None:
    candidates = slug_candidates(area)
    return candidates[0] if candidates else None


def slug_candidates(area: Area) -> list[str]:
    """Slugs RealAdvisor might use for an area, most likely first.

    The scheme depends on the kind of place: cities are "stadt-winterthur",
    smaller municipalities "8304-wallisellen" with their *main* postcode, and
    the postcode nearest the area centre is often a secondary one (8401, not
    8400). There is no lookup endpoint, so the source tries these in order and
    remembers the first that answers.
    """
    if area.realadvisor_slug:
        return [area.realadvisor_slug.strip("/ ")]
    nearest = nearest_postcode(area.lat, area.lon)
    if nearest is None or not nearest[1]:
        return []
    plz, place = nearest
    # "Zürich (Kreis 4)" style names: the bracket is not part of the slug.
    name = slugify(place.split("(")[0])
    main_plz = plz[:3] + "0"
    out = [f"stadt-{name}", f"{plz}-{name}", f"{main_plz}-{name}", f"gemeinde-{name}"]
    return list(dict.fromkeys(out))


def rsc_blob(page: str) -> str:
    """Concatenate the decoded React Server Components chunks."""
    parts = []
    for chunk in _PUSH.findall(page):
        try:
            parts.append(json.loads('"' + chunk + '"'))
        except ValueError:
            continue
    return "".join(parts)


def balanced_object(text: str, start: int) -> str | None:
    """The JSON object starting at text[start] ('{'), honouring strings."""
    depth, in_string, escaped = 0, False, False
    for j in range(start, len(text)):
        ch = text[j]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:j + 1]
    return None


def extract_listings(blob: str) -> list[dict]:
    listings, seen = [], set()
    # A pattern rather than a literal, so a change in the stream's whitespace
    # does not silently turn every page into "no listings".
    for match in _LISTING.finditer(blob):
        raw = balanced_object(blob, match.start())
        if raw is None:
            continue
        try:
            record = json.loads(raw)["listing"]
        except (ValueError, KeyError, TypeError):
            continue
        if record.get("id") in seen:
            continue
        seen.add(record.get("id"))
        listings.append(record)
    return listings


def _resolve(value, blob: str):
    """Follow a "$72"-style RSC text reference; return other values as-is."""
    if not (isinstance(value, str) and re.fullmatch(r"\$[0-9a-f]+", value)):
        return value
    row = value[1:]
    match = re.search(rf"(?:^|\n){row}:T([0-9a-f]+),", blob)
    if not match:
        return None
    # The length is in UTF-8 bytes, not characters.
    length = int(match.group(1), 16)
    return blob[match.end():].encode("utf-8")[:length].decode("utf-8", errors="ignore")


def card_urls(page: str) -> dict[str, str]:
    """storage file_name -> listing URL, from the rendered cards."""
    out: dict[str, str] = {}
    anchors = list(_CARD.finditer(page))
    for index, anchor in enumerate(anchors):
        end = anchors[index + 1].start() if index + 1 < len(anchors) else len(page)
        for img in _IMG.finditer(page, anchor.end(), end):
            encoded = img.group(1)
            try:
                decoded = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
            except (ValueError, UnicodeDecodeError):
                continue
            marker = "/aggregator-images/"
            if marker in decoded:
                out.setdefault(decoded.split(marker, 1)[1], BASE + anchor.group(1))
    return out


def proxied(storage_url: str, width: int, height: int) -> str:
    encoded = base64.urlsafe_b64encode(storage_url.encode()).decode().rstrip("=")
    return IMGPROXY.format(w=width, h=height) + encoded


def clean_text(text: str | None) -> str:
    if not text:
        return ""
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    return html.unescape(_TAGS.sub("", text)).strip()


class RealAdvisorSource(PropertySource):
    platform = "realadvisor"

    def __init__(self, timeout: int = 30):
        super().__init__(timeout)
        self.delay = get_config().realadvisor_delay_seconds
        self._client.headers["Accept"] = "text/html,application/xhtml+xml"

    def _resolve_slug(self, area: Area, offer: str, path: str):
        """(slug, first page) for an area, probing candidates on first use.

        The answer is cached in the geo cache, so the probing -- a few 404s at
        the source's polite delay -- happens once per area, not per cycle.
        """
        from dealcourier.realestate import geo

        candidates = slug_candidates(area)
        key = f"realadvisor-slug:{round(area.lat, 3)}:{round(area.lon, 3)}:{area.realadvisor_slug or ''}"
        known = geo.cache_get(key, "geocode")
        if isinstance(known, str):
            candidates = [known] + [c for c in candidates if c != known]
        for slug in candidates:
            response = self._get(f"{BASE}/de/{offer}/{slug}/{path}", quiet=True)
            if response is not None:
                if known != slug:
                    geo.cache_put(key, slug)
                return slug, response
        return None, None

    def search_area(self, area: Area, criteria: Criteria, seen: set[str]) -> list[RawListing]:
        offer = OFFER_PATH[criteria.offer_type]
        paths = [(c, CATEGORY_PATH[c]) for c in criteria.categories if c in CATEGORY_PATH]
        if not paths:
            return []
        slug, first = self._resolve_slug(area, offer, paths[0][1])
        if not slug:
            self.logger.warning(
                f"realadvisor: no page found for {area.label} (tried "
                f"{', '.join(slug_candidates(area))}); set its RealAdvisor slug in the hunt")
            return []
        results: list[RawListing] = []
        for index, (category, path) in enumerate(paths):
            url = f"{BASE}/de/{offer}/{slug}/{path}"
            response = first if index == 0 else self._get(url)
            if response is None:
                continue
            for listing in self.parse_page(response.text, criteria.offer_type, category, url):
                if listing.platform_id in seen:
                    continue
                # A slug names a whole municipality; the circle is the search.
                if listing.latitude is not None and haversine_km(
                        area.lat, area.lon, listing.latitude, listing.longitude) > area.radius_km:
                    continue
                results.append(listing)
        return results

    def parse_page(self, page: str, offer: str, category: str, page_url: str) -> list[RawListing]:
        blob = rsc_blob(page)
        records = extract_listings(blob)
        if not records:
            self.logger.warning(f"realadvisor: no listings parsed from {page_url}")
            return []
        urls = card_urls(page)
        parsed = []
        for record in records:
            listing = self.parse(record, blob, urls, offer, category, page_url)
            if listing is not None:
                parsed.append(listing)
        return parsed

    def parse(self, r: dict, blob: str, urls: dict[str, str], offer: str,
              category: str, page_url: str) -> RawListing | None:
        listing_id = r.get("id")
        if listing_id is None:
            return None
        if offer == "rent":
            price = r.get("gross_rent_monthly")
            if not price and r.get("rent_net_monthly"):
                price = r["rent_net_monthly"] + (r.get("rent_extra") or 0)
        else:
            price = r.get("sale_price")
        if not price:
            return None

        images = []
        for img in r.get("images") or []:
            name, bucket = img.get("file_name"), img.get("bucket_name") or "aggregator-images"
            if name:
                images.append((name, f"https://storage.googleapis.com/{bucket}/{name}"))
        url = next((urls[name] for name, _ in images if name in urls), None)

        titles = r.get("translated_titles") or {}
        title = r.get("title") or titles.get("de") or titles.get("en") or "RealAdvisor listing"
        description = clean_text(_resolve(r.get("description"), blob))
        bullets = (r.get("bullet_points") or {}).get("de") or []
        if bullets:
            description = "\n".join(f"• {b}" for b in bullets) + ("\n\n" + description if description else "")

        listed_at = None
        if r.get("created_at"):
            try:
                listed_at = datetime.fromisoformat(r["created_at"].replace("Z", "+00:00"))
            except ValueError:
                pass

        lat, lon = r.get("lat"), r.get("lng")
        return RawListing(
            platform=self.platform,
            platform_id=str(listing_id),
            title=str(title).strip(),
            description=description,
            category=category,
            price=int(round(float(price))),
            # The search page is the fallback when the card join misses: it
            # still lands next to the listing rather than nowhere.
            url=url or page_url,
            image_url=proxied(images[0][1], 750, 422) if images else None,
            seller_name=r.get("agency_name"),
            postcode=r.get("postcode"),
            location=r.get("locality"),
            listed_at=listed_at,
            latitude=lat,
            longitude=lon,
            geo_precision="exact" if lat is not None and r.get("street_number") else (
                "address" if lat is not None else None),
            rooms=r.get("number_of_rooms"),
            living_area_m2=r.get("living_surface") or r.get("computed_surface"),
            image_urls=[proxied(u, 1280, 720) for _, u in images],
            property_details={
                "offer_type": offer,
                "category": category,
                "rent_net": r.get("rent_net_monthly"),
                "rent_charges": r.get("rent_extra"),
                "year_built": r.get("construction_year"),
                "year_renovated": r.get("renovation_year"),
                "bathrooms": r.get("number_of_bathrooms"),
                "address": r.get("address"),
                "canton": r.get("state"),
                "agency": r.get("agency_name"),
                "via": r.get("portal"),
                "price_m2_yearly": r.get("gross_rent_m2yearly"),
                "url_is_search_page": url is None,
                "features": [],
                "source_note": "realadvisor aggregator",
            },
        )
