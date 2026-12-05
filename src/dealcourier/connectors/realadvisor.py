"""realadvisor.ch, a Swiss real-estate aggregator.

Worth having because it republishes inventory from portals that block
automated access (Homegate and ImmoScout24 images live under `IDX/smg/` in its
bucket, plus Newhome, Immobilier.ch, iCasa and agencies), with coordinates,
rooms, area and full galleries.

Search pages carry listing records inside HTML `<div data-props="...">` JSON
attributes (prior to Nov 2026 in Next.js `self.__next_f` RSC chunks), 24 per
page, newest first. For unseen listings within radius and price bounds, a
bounded number of detail pages are fetched to retrieve the full description,
full photo gallery and `original_id` (`smg_id` for SMG portals).
"""

import base64
import html
import json
import re

from dealcourier.connectors.base import Connector, Query, Sighting, iso
from dealcourier.geo import haversine_km, nearest_postcode

BASE = "https://realadvisor.ch"
IMGPROXY = "https://img.realadvisor.ch/_/rs:fill:{w}:{h}:1:0/q:60/"
CATEGORY_PATH = {"apartment": "wohnung", "house": "haus", "room": "wg-zimmer"}
OFFER_PATH = {"rent": "mieten", "buy": "kaufen"}
MAX_DETAIL = 5

_PUSH = re.compile(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)', re.S)
_PROPS = re.compile(r'data-props="([^"]+)"')
_CARD = re.compile(r'href="(/de/(?:mieten|kaufen)/[a-z-]+/[^"]+)"')
_CARD_ANCHOR = re.compile(
    r'<a\b[^>]*href="(/de/(?:(?:mieten|kaufen)/[a-z-]+/[^"]+-[A-Z0-9]{4}-[A-Z0-9]{4}|listing-clickout\?[^"]+))"[^>]*>(.*?)</a>',
    re.S,
)
_CLICKOUT_SLUG = re.compile(r"(?:^|[?&])listingSlug=([^&\s]+)")
_IMG = re.compile(r'https://img\.realadvisor\.ch/_/[^"\s,]*?/([A-Za-z0-9_-]{40,})')
_LI = re.compile(r"<li\b[^>]*>(.*?)</li>", re.S)
_TAGS = re.compile(r"<[^>]+>")
_LISTING = re.compile(r'\{"listing":\s*\{"id"')

_FEATURE_FLAGS = (
    ("has_balcony", "balcony"),
    ("has_elevator", "lift"),
    ("has_parking", "parking"),
    ("has_garage", "parking"),
    ("has_dish_washer", "dishwasher"),
    ("has_washing_machine", "washing_machine"),
    ("is_animal_friendly", "pets_allowed"),
    ("has_view", "view"),
    ("is_wheelchair_accessible", "wheelchair"),
    ("is_minergie_certified", "minergie"),
)


def slugify(text: str) -> str:
    table = str.maketrans({"ä": "a", "ö": "o", "ü": "u", "é": "e", "è": "e",
                           "ê": "e", "à": "a", "â": "a", "ç": "c", "ô": "o",
                           "î": "i", "ï": "i", "û": "u", "ß": "ss"})
    return re.sub(r"[^a-z0-9]+", "-", text.lower().translate(table)).strip("-")


def slug_candidates(area: dict) -> list[str]:
    """Slugs RealAdvisor might use for an area, most likely first.

    The scheme depends on the kind of place: cities are "stadt-winterthur",
    smaller municipalities "8304-wallisellen" with their *main* postcode, and
    the postcode nearest the area centre is often a secondary one (8401, not
    8400). There is no lookup endpoint, so these are tried in order.
    """
    if area.get("realadvisor_slug"):
        return [area["realadvisor_slug"].strip("/ ")]
    nearest = nearest_postcode(area["lat"], area["lon"], RealAdvisor.country)
    if nearest is None or not nearest[1]:
        return []
    plz, place = nearest
    # "Zürich (Kreis 4)" style names: the bracket is not part of the slug.
    name = slugify(place.split("(")[0])
    out = [f"stadt-{name}", f"{plz}-{name}", f"{plz[:3]}0-{name}", f"gemeinde-{name}"]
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
        try:
            record = json.loads(raw)["listing"]
        except (ValueError, KeyError, TypeError):
            continue
        if record.get("id") not in seen:
            seen.add(record.get("id"))
            listings.append(record)
    return listings


def props_listings(page: str) -> list[dict]:
    """Extract listing dicts from `<div data-props="...">` JSON payloads."""
    listings, seen = [], set()
    for raw in _PROPS.findall(page):
        if "listings" not in raw:
            continue
        try:
            obj = json.loads(html.unescape(raw))
        except ValueError:
            continue
        items = obj.get("listings") if isinstance(obj, dict) else None
        if not isinstance(items, list):
            continue
        for record in items:
            if isinstance(record, dict) and record.get("id") is not None and record["id"] not in seen:
                seen.add(record["id"])
                listings.append(record)
    return listings


def _decode_card_images(chunk: str) -> list[str]:
    """Decode imgproxy URLs inside a card anchor, keeping only property photos."""
    urls: list[str] = []
    for encoded in dict.fromkeys(_IMG.findall(chunk)):
        try:
            decoded = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
        except (ValueError, UnicodeDecodeError):
            continue
        if "img.realadvisor.ch/_/" in decoded:
            continue
        if "/aggregator-images/" in decoded or "storage.googleapis.com/" in decoded:
            urls.append(decoded)
    return urls


def extract_cards(page: str, offer_path: str, cat_path: str) -> list[dict]:
    """Extract rendered card URLs, cover/gallery images and bullets in order."""
    cards: list[dict] = []
    seen_hrefs: set[str] = set()
    for href_raw, body in _CARD_ANCHOR.findall(page):
        if href_raw in seen_hrefs:
            continue
        seen_hrefs.add(href_raw)
        href = html.unescape(href_raw)
        if href.startswith("/de/listing-clickout?"):
            slug_m = _CLICKOUT_SLUG.search(href)
            url = f"{BASE}/de/{offer_path}/{cat_path}/{slug_m.group(1)}" if slug_m else None
        else:
            url = BASE + href
        bullets = list(dict.fromkeys(
            b for b in (clean_text(li) for li in _LI.findall(body)) if b
        ))
        cards.append({
            "url": url,
            "storage_urls": _decode_card_images(body),
            "bullets": bullets,
            "text_plain": clean_text(body),
        })
    return cards


def parse_detail(page: str, listing_id: int) -> dict | None:
    """Extract full listing metadata and image gallery from a detail page."""
    listing_data = None
    gallery = None
    for raw in _PROPS.findall(page):
        if '"listing"' not in raw and "&quot;listing&quot;" not in raw \
                and not raw.startswith("{&quot;images&quot;") and not raw.startswith('{"images"'):
            continue
        try:
            obj = json.loads(html.unescape(raw))
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        cand = obj.get("listing")
        if isinstance(cand, dict) and cand.get("id") == listing_id:
            listing_data = cand
        imgs = obj.get("images")
        if isinstance(imgs, list) and imgs and isinstance(imgs[0], dict):
            gallery = imgs
    if listing_data is None:
        return None
    if gallery and not listing_data.get("images"):
        listing_data["images"] = gallery
    return listing_data


def _resolve(value, blob: str):
    """Follow a "$72"-style RSC text reference; return other values as-is."""
    if not (isinstance(value, str) and re.fullmatch(r"\$[0-9a-f]+", value)):
        return value
    match = re.search(rf"(?:^|\n){value[1:]}:T([0-9a-f]+),", blob)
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
    text = re.sub(r"<br\s*/?>|</p>|</li>", "\n", text, flags=re.I)
    return html.unescape(_TAGS.sub("", text)).strip()


def _storage_urls(record: dict, card: dict | None = None) -> list[str]:
    imgs = [f"https://storage.googleapis.com/{img.get('bucket_name') or 'aggregator-images'}/{img['file_name']}"
            for img in record.get("images") or [] if isinstance(img, dict) and img.get("file_name")]
    if not imgs and card:
        imgs = list(card.get("storage_urls") or [])
    return list(dict.fromkeys(imgs))


def _features_from_detail(record: dict) -> list[str]:
    return sorted({feat for key, feat in _FEATURE_FLAGS if record.get(key)})


def _smg_id(record: dict) -> str | None:
    orig = str(record.get("original_id") or "").strip()
    if record.get("portal") in ("homegate", "immoscout24") and orig.isdigit():
        return orig
    return None


def _compose_description(record: dict, blob: str = "", card: dict | None = None) -> str:
    description = clean_text(_resolve(record.get("description"), blob))
    bp = record.get("bullet_points") or {}
    bullets = bp.get("de") or bp.get("en") or [] if isinstance(bp, dict) else []
    if not bullets and card:
        bullets = card.get("bullets") or []
    if bullets:
        prefix = "\n".join(f"• {b}" for b in bullets)
        return prefix + ("\n\n" + description if description else "")
    return description


def _compose_address(record: dict) -> str | None:
    if record.get("address"):
        return record["address"]
    street = " ".join(str(x) for x in (record.get("route"), record.get("street_number")) if x).strip()
    city = " ".join(str(x) for x in (record.get("postcode"), record.get("locality")) if x).strip()
    return ", ".join(x for x in (street, city) if x) or None


class RealAdvisor(Connector):
    name = "realadvisor"
    country, currency = "CH", "CHF"
    query_types = {"area"}
    # Server-rendered aggregator pages: the gentler pace.
    min_gap, max_per_hour = 6.0, 60
    # Area -> the slug that answered. Kept for the life of the process, so
    # probing -- a few 404s at the polite gap -- happens once per area.
    _slugs: dict[tuple, str] = {}

    def __init__(self, timeout: int | None = None):
        super().__init__(timeout)
        self._client.headers["Accept"] = "text/html,application/xhtml+xml"

    def _resolve_slug(self, area: dict, offer: str, path: str):
        """(slug, first page) for an area, probing candidates on first use."""
        key = (round(area["lat"], 3), round(area["lon"], 3), area.get("realadvisor_slug"))
        known = self._slugs.get(key)
        candidates = slug_candidates(area)
        if known:
            candidates = [known] + [c for c in candidates if c != known]
        for slug in candidates:
            response = self._get(f"{BASE}/de/{offer}/{slug}/{path}", quiet=True)
            if response is not None:
                self._slugs[key] = slug
                return slug, response
            if self._error:     # blocked or down, not a wrong slug
                break
        return None, None

    def _enrich_detail(self, sighting: Sighting) -> None:
        prev_error = self._error
        response = self._get(sighting.url, quiet=True)
        if response is None:
            if self._error != "blocked":
                self._error = prev_error
            return
        detail = parse_detail(response.text, int(sighting.source_id))
        if not detail:
            return
        desc = _compose_description(detail)
        if desc:
            sighting.text = desc
        addr = _compose_address(detail)
        if addr:
            sighting.address = addr
            if detail.get("street_number") and sighting.lat is not None:
                sighting.geo_precision = "exact"
        storage = _storage_urls(detail)
        if storage:
            sighting.images = [proxied(u, 1280, 720) for u in storage]
            sighting.attributes["thumbnail"] = proxied(storage[0], 750, 422)
        a = sighting.attributes
        if detail.get("living_surface") and not a.get("living_area_m2"):
            a["living_area_m2"] = detail["living_surface"]
        for dst, src in (("rent_net", "rent_net_monthly"), ("rent_charges", "rent_extra"),
                         ("price_m2_yearly", "gross_rent_m2yearly"), ("floor", "floor_of_flat"),
                         ("available_from", "available_from")):
            if detail.get(src) is not None:
                a[dst] = detail[src]
        smg = _smg_id(detail)
        if smg:
            a["smg_id"] = smg
        features = _features_from_detail(detail)
        if features:
            a["features"] = features
        if detail.get("is_furnished"):
            a["is_furnished"] = True

    def _fetch(self, query: Query) -> list[Sighting]:
        area, filters = query.value, query.filters
        offer_type = filters.get("offer_type", "rent")
        offer = OFFER_PATH[offer_type]
        known = filters.get("known_ids") or set()
        price_max = filters.get("price_max")
        paths = [(c, CATEGORY_PATH[c]) for c in filters.get("categories") or ["apartment"]
                 if c in CATEGORY_PATH]
        if not paths:
            return []
        slug, first = self._resolve_slug(area, offer, paths[0][1])
        if not slug:
            if not self._error:
                self._fail("format", f"no page found for {area.get('label')} (tried "
                           f"{', '.join(slug_candidates(area))}); set its RealAdvisor slug in the hunt")
            return []
        results: list[Sighting] = []
        detail_budget = MAX_DETAIL
        for index, (category, path) in enumerate(paths):
            url = f"{BASE}/de/{offer}/{slug}/{path}"
            response = first if index == 0 else self._get(url)
            if response is None:
                continue
            for s, needs_detail in self._parse_with_flags(response.text, offer_type, category, url):
                # A slug names a whole municipality; the circle is the search.
                if s.source_id in known:
                    continue
                if s.lat is not None and haversine_km(area["lat"], area["lon"], s.lat, s.lon) > area["radius_km"]:
                    continue
                if detail_budget > 0 and needs_detail and not s.attributes.get("url_is_search_page") \
                        and (not price_max or (s.price or 0) <= price_max * 1.1):
                    self._enrich_detail(s)
                    detail_budget -= 1
                results.append(s)
        return results

    def _parse_with_flags(self, page: str, offer: str, category: str, page_url: str) -> list[tuple[Sighting, bool]]:
        records = props_listings(page)
        if records:
            offer_path = OFFER_PATH.get(offer, "mieten")
            cat_path = CATEGORY_PATH.get(category, "wohnung")
            cards = extract_cards(page, offer_path, cat_path)
            paired = len(cards) == len(records)
            out: list[tuple[Sighting, bool]] = []
            for idx, record in enumerate(records):
                card = cards[idx] if paired else next(
                    (c for c in cards if (record.get("title") or "")[:20] and (record["title"][:20] in c["text_plain"])),
                    None,
                )
                s = self.parse(record, "", {}, offer, category, page_url, card=card)
                if s is not None:
                    out.append((s, not record.get("description") and card is not None))
            return out

        blob = rsc_blob(page)
        records = extract_listings(blob)
        if not records:
            self._fail("format", f"no listings parsed from {page_url}")
            return []
        urls = card_urls(page)
        return [(s, False) for s in (self.parse(r, blob, urls, offer, category, page_url) for r in records) if s]

    def parse_page(self, page: str, offer: str, category: str, page_url: str) -> list[Sighting]:
        return [s for s, _ in self._parse_with_flags(page, offer, category, page_url)]

    def parse(self, r: dict, blob: str, urls: dict[str, str], offer: str,
              category: str, page_url: str, card: dict | None = None) -> Sighting | None:
        listing_id = r.get("id")
        if offer == "rent":
            price = r.get("gross_rent_monthly")
            if not price and r.get("rent_net_monthly"):
                price = r["rent_net_monthly"] + (r.get("rent_extra") or 0)
        else:
            price = r.get("sale_price")
        if listing_id is None or not price:
            return None

        raw_imgs = [(img["file_name"], f"https://storage.googleapis.com/"
                     f"{img.get('bucket_name') or 'aggregator-images'}/{img['file_name']}")
                    for img in r.get("images") or [] if isinstance(img, dict) and img.get("file_name")]
        url = next((urls[name] for name, _ in raw_imgs if name in urls), None)
        if url is None and card:
            url = card.get("url")
        storage = [u for _, u in raw_imgs] if raw_imgs else list((card or {}).get("storage_urls") or [])

        titles = r.get("translated_titles") or {}
        title = r.get("title") or titles.get("de") or titles.get("en") or "RealAdvisor listing"
        description = _compose_description(r, blob, card)

        lat, lon = r.get("lat"), r.get("lng")
        attrs = {
            "offer_type": offer, "category": category,
            "rooms": r.get("number_of_rooms"),
            "living_area_m2": r.get("living_surface") or r.get("computed_surface"),
            "seller": r.get("agency_name"), "listed_at": iso(r.get("created_at")),
            "thumbnail": proxied(storage[0], 750, 422) if storage else None,
            "rent_net": r.get("rent_net_monthly"), "rent_charges": r.get("rent_extra"),
            "year_built": r.get("construction_year"),
            "year_renovated": r.get("renovation_year"),
            "bathrooms": r.get("number_of_bathrooms"),
            "canton": r.get("state"), "agency": r.get("agency_name"), "via": r.get("portal"),
            "price_m2_yearly": r.get("gross_rent_m2yearly"),
            "smg_id": _smg_id(r),
            "url_is_search_page": url is None,
            "features": _features_from_detail(r),
            "source_note": "realadvisor aggregator",
        }
        return self.sighting(
            source_id=str(listing_id), title=str(title).strip(), text=description,
            price=int(round(float(price))), price_period="month" if offer == "rent" else "once",
            # The search page is the fallback when the card join misses: it
            # still lands next to the listing rather than nowhere.
            url=url or page_url,
            lat=lat, lon=lon,
            geo_precision="exact" if lat is not None and r.get("street_number") else (
                "address" if lat is not None else None),
            postcode=r.get("postcode"), place=r.get("locality"), address=_compose_address(r),
            images=[proxied(u, 1280, 720) for u in storage],
            attributes=attrs,
        )
