"""Listings from Homegate and Comparis alert emails.

Both portals block automated access (DataDome), but both send saved-search
alerts by email. This module reads those from a dedicated mailbox over IMAP
and turns each listing card into a normal property listing, which then goes
through the same store / dedupe / evaluate / alert pipeline as everything else.

What an alert carries (checked against real samples, 2026-10-08):

* Homegate: the listing id (in the link), street address, m², rooms, rent and
  one photo whose URL also contains the id. The id is the same one Flatfox
  stores as `smg_id`, so a Homegate alert can be linked exactly to a full
  Flatfox record when one exists.
* Comparis: title, rent, street address, rooms, m², usually one photo, and a
  redirect link that works in a browser but not for scripts. Two sections: new
  listings and "updated price". Cards sometimes lack m², rooms or price.

Neither has the description, the gallery or the floor. A hunt can declare
what its alert filters already guarantee (balcony, not ground floor), which
stands in for the missing fields.

The mailbox is only ever read: no message is deleted, moved or marked read.
Progress is a UID watermark kept in the settings table.
"""

import email
import email.policy
import hashlib
import imaplib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.message import EmailMessage

from dealcourier.scrapers.base import RawListing

logger = logging.getLogger("dealcourier.realestate.mailalerts")

COMPARIS_SENDER = "comparis.ch"
HOMEGATE_SENDER = "homegate.ch"

# What a hunt may declare its alert filters already guarantee.
GUARANTEES = ("balcony", "not_ground_floor")


@dataclass
class AlertListing:
    source: str                     # comparis | homegate
    listing_id: str
    title: str
    url: str
    price: int | None = None
    street: str | None = None
    postcode: str | None = None
    place: str | None = None
    rooms: float | None = None
    area_m2: float | None = None
    image: str | None = None
    offer_type: str = "rent"
    alert_name: str | None = None
    price_update: bool = False


# ─── Shared parsing helpers ─────────────────────────────────────

_PRICE = re.compile(r"CHF\s*([\d'’,. ]+)")
_ROOMS = re.compile(r"(\d+(?:[.,]\d)?)\s*(?:rooms?|Zimmer|pièces?|locali)\b", re.I)
_AREA = re.compile(r"(\d+(?:[.,]\d)?)\s*m(?:²|2)\b", re.I)
_PLZ_PLACE = re.compile(r"\b(\d{4})\s+(.+)$")
# Not a home: these are judged out before any lookup or model call.
_NOT_A_HOME = re.compile(
    r"\b(parkplatz|einstellplatz|garage|tiefgaragenplatz|lager|hobbyraum|bastelraum|"
    r"büro|buero|gewerbe|atelier|laden|verkaufsfläche|praxis|local commercial|"
    r"dépôt|depot|parking|place de parc|bureau|magasin|take-away|takeaway|restaurant|"
    r"gastro|bistro|ladenlokal|geschäftslokal|kiosk)\w*",
    re.I,
)


def fix_mojibake(text: str) -> str:
    """'GemÃ¼tliches' -> 'Gemütliches': UTF-8 read as Latin-1 once upstream."""
    if "Ã" in text or "Â" in text:
        try:
            return text.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return text
    return text


def parse_price(text: str) -> int | None:
    """'CHF 1’740.–', 'CHF 1,845', 'CHF 2’450.00' -> int."""
    match = _PRICE.search(text)
    if not match:
        return None
    amount = match.group(1).strip()
    amount = re.sub(r"[.,]\s*[–-]+$", "", amount)   # "1’740.–"
    amount = re.sub(r"[.,]\d{2}$", "", amount)      # "2’450.00"
    digits = re.sub(r"\D", "", amount)              # thousands: ’ ' , or space
    return int(digits) if digits else None


def parse_address(text: str) -> tuple[str | None, str | None, str | None]:
    """'Nordstrasse 274, 8037 Zürich' / 'Avenue de Cour 12 | 1007 Lausanne' /
    '8121 Benglen' -> (street, plz, place)."""
    text = text.strip().strip("|").strip()
    parts = [p.strip() for p in re.split(r"\s*[|,]\s*", text) if p.strip()]
    for i in range(len(parts) - 1, -1, -1):
        match = _PLZ_PLACE.search(parts[i])
        if match:
            street = ", ".join(parts[:i]) or None
            return street, match.group(1), match.group(2).strip()
    return text or None, None, None


def _num(match) -> float | None:
    return float(match.group(1).replace(",", ".")) if match else None


def category_of(title: str) -> str:
    from dealcourier.realestate.sources.tutti import classify

    if _NOT_A_HOME.search(title):
        return "other"
    return classify(title, 0)[1]


def body(msg: EmailMessage, content_type: str) -> str:
    for part in msg.walk():
        if part.get_content_type() == content_type:
            try:
                return part.get_content()
            except (LookupError, UnicodeDecodeError):
                payload = part.get_payload(decode=True) or b""
                return payload.decode("utf-8", errors="replace")
    return ""


def sender(msg: EmailMessage) -> str:
    return (msg.get("From") or "").lower()


# ─── Comparis ───────────────────────────────────────────────────

_DISPATCH = re.compile(r"^<(https://[a-z]+\.comparis\.ch/comparis/dispatcher/go\?cgid=[^>\s]+)>$")
_IMG = re.compile(r"<img\b[^>]*>", re.I)
_ATTR = lambda name: re.compile(name + r'="([^"]*)"', re.I)  # noqa: E731
_SRC, _ALT = _ATTR("src"), _ATTR("alt")


def comparis_identity(item: AlertListing) -> str:
    """Comparis gives no listing id, and its link ids differ per email. The
    card itself is the identity -- without the price, so a price update maps
    onto the listing it updates."""
    key = "|".join(str(x or "").lower().strip() for x in
                   (item.postcode, item.street, item.rooms, item.area_m2, item.title[:60]))
    return "c" + hashlib.sha1(key.encode()).hexdigest()[:16]


def parse_comparis(msg: EmailMessage) -> list[AlertListing]:
    text = body(msg, "text/plain")
    lines = [fix_mojibake(line.strip()) for line in text.splitlines()]
    lines = [line for line in lines if line]

    alert = None
    for line in lines:
        match = re.match(r"(?:Your search alert|Ihr Suchabo|Ihr Suchauftrag|Votre alerte)\s+(.+)", line, re.I)
        if match:
            alert = match.group(1).strip()
            break
    offer = "buy" if re.search(r"Category:\s*Buy|Kategorie:\s*Kaufen", text, re.I) else "rent"

    # Cards below this heading are price changes to listings sent before.
    # Decided by position, not by a flag set while walking: the heading sits
    # right after a card's closing link, where the walk can step over it.
    update_from = next(
        (k for k, line in enumerate(lines)
         if re.search(r"based on updated prices|aktualisierte[mn]? Preis|prix mis à jour", line, re.I)),
        len(lines),
    )

    cards: list[AlertListing] = []
    seen_links: set[str] = set()
    i = 0
    while i < len(lines):
        line = lines[i]
        match = _DISPATCH.match(line)
        # A card starts with the link followed by its title; the link also
        # closes the card ("Contact seller <link>"), which is followed by
        # another link or a footer instead.
        if match and i + 1 < len(lines) and not _DISPATCH.match(lines[i + 1]) \
                and not lines[i + 1].lower().startswith(("contact", "kontakt", "manage", "delete")):
            link = match.group(1)
            title = lines[i + 1]
            price_update = i > update_from
            j = i + 2
            fields: list[str] = []
            while j < len(lines) and not _DISPATCH.match(lines[j]) \
                    and not lines[j].lower().startswith(("contact seller", "anbieter kontaktieren", "contacter")):
                fields.append(lines[j])
                j += 1
            i = j
            if link in seen_links:  # each card appears twice (desktop + mobile)
                continue
            item = AlertListing(source="comparis", listing_id="", title=title, url=link,
                                alert_name=alert, offer_type=offer, price_update=price_update)
            for f in fields:
                if f.upper().startswith("CHF") and item.price is None:
                    item.price = parse_price(f)
                elif _PLZ_PLACE.search(f) and not (_ROOMS.search(f) or _AREA.search(f)):
                    item.street, item.postcode, item.place = parse_address(f)
                elif _ROOMS.search(f) or _AREA.search(f):
                    item.rooms = _num(_ROOMS.search(f))
                    item.area_m2 = _num(_AREA.search(f))
            # A real card has a place and at least one fact. Footer links
            # ("Manage search alerts", the sign-off with Comparis' own
            # address) are followed by text that looks like a title too.
            if not item.postcode or not (item.price or item.rooms or item.area_m2):
                continue
            seen_links.add(link)
            item.listing_id = comparis_identity(item)
            cards.append(item)
            continue
        i += 1

    # Photos: the HTML carries one image per card with the title as alt text,
    # in card order. Placeholders mean "no photo".
    images: list[tuple[str, str]] = []
    for tag in _IMG.findall(body(msg, "text/html")):
        src, alt = _SRC.search(tag), _ALT.search(tag)
        if not src or not alt:
            continue
        url = src.group(1)
        if "datacollect" in url or "empty-state" in url:
            images.append((fix_mojibake(_html_unescape(alt.group(1))).strip(), url))
    used: set[int] = set()
    for card in cards:
        for k, (alt, url) in enumerate(images):
            if k not in used and alt == card.title:
                used.add(k)
                card.image = None if "empty-state" in url else url
                break
    return cards


def _html_unescape(text: str) -> str:
    import html

    return html.unescape(text)


# ─── Homegate and ImmoScout24 (SMG) ─────────────────────────────
# Both portals belong to SMG and send the same alert template. They also share
# listing ids -- the same photo is served by both image hosts under the same
# id -- which is what Flatfox records as `smg_id`, so a flat seen through any
# of the three is recognised as one.

SMG_SOURCES = {
    # source: (sender domain, site, image host)
    "homegate": (HOMEGATE_SENDER, "https://www.homegate.ch", "media2.homegate.ch"),
    "immoscout24": ("immoscout24.ch", "https://www.immoscout24.ch", "cdn.immoscout24.ch"),
}

_SMG_LINK = re.compile(r"^https://www\.(?:homegate|immoscout24)\.ch/(mieten|kaufen|rent|buy)/(\d+)")
# Any link line starts a card. ImmoScout24 wraps listing links in a click
# tracker with no id in it; Homegate links directly.
_CARD_LINK = re.compile(r"^https?://\S+$")
_SMG_IMG = re.compile(
    r"https://(?:media2\.homegate\.ch|cdn\.immoscout24\.ch)/[^\"'\s]*?/listings/v2/[^/\"'\s]+/(\d+)/image/"
    r"[^\"'\s]+\.(?:jpg|jpeg|png|webp)",
    re.I,
)
_FOOTER = re.compile(r"^(suchkriterien|search criteria|critères|nachmieter gesucht|suchabo|abmelden)", re.I)


def full_size(url: str) -> str:
    """Drop the email thumbnail transform; the plain path is the original."""
    return re.sub(r"(https://(?:media2\.homegate\.ch|cdn\.immoscout24\.ch))/[^/]*?(?:/t_[^/]+)+/listings/",
                  r"\1/listings/", url)


def smg_identity(item: AlertListing) -> str:
    """Fallback when a card's id cannot be recovered (see parse_smg)."""
    key = "|".join(str(x or "").lower() for x in (item.postcode, item.street, item.rooms, item.area_m2))
    return "s" + hashlib.sha1(key.encode()).hexdigest()[:16]


def parse_smg(msg: EmailMessage, source: str) -> list[AlertListing]:
    _, site, _ = SMG_SOURCES[source]
    nonblank = [line.strip() for line in body(msg, "text/plain").splitlines() if line.strip()]

    alert = None
    subject = msg.get("Subject") or ""
    match = re.search(r"['‘’\"«]([^'‘’\"»]+)['‘’\"»]\s*$", subject)
    if match:
        alert = match.group(1)
    elif len(nonblank) > 1 and nonblank[0].lower().startswith(("hier", "here", "voici")):
        alert = nonblank[1]
    is_update = bool(re.search(r"preis|price|prix", subject, re.I)) and not re.search(r"neue|new|nouv", subject, re.I)

    # Listing photos in card order; their URL carries the listing id.
    photos: list[tuple[str, str]] = []
    for m in _SMG_IMG.finditer(body(msg, "text/html")):
        if not photos or photos[-1][0] != m.group(1):
            photos.append((m.group(1), full_size(m.group(0))))

    cards: list[AlertListing] = []
    for i, line in enumerate(nonblank):
        if not _CARD_LINK.match(line):
            continue
        fields = []
        for f in nonblank[i + 1:i + 7]:
            if _CARD_LINK.match(f) or _FOOTER.match(f):
                break
            fields.append(f)
        item = AlertListing(source=source, listing_id="", title="", url=line,
                            alert_name=alert, price_update=is_update)
        for f in fields:
            if f.upper().startswith("CHF") and item.price is None:
                item.price = parse_price(f)
            elif _ROOMS.search(f) and item.rooms is None and not _PLZ_PLACE.search(f):
                item.rooms = _num(_ROOMS.search(f))
            elif _AREA.search(f) and item.area_m2 is None and not _PLZ_PLACE.search(f):
                item.area_m2 = _num(_AREA.search(f))
            elif _PLZ_PLACE.search(f) and item.postcode is None:
                item.street, item.postcode, item.place = parse_address(f)
        # Footer links (post an ad, unsubscribe) are links too; a card has a
        # place and at least one fact.
        if not item.postcode or not (item.price or item.rooms or item.area_m2):
            continue
        direct = _SMG_LINK.match(line)
        if direct:
            item.listing_id = direct.group(2)
            item.offer_type = "buy" if direct.group(1) in ("kaufen", "buy") else "rent"
        cards.append(item)

    # Ids for tracked links come from the photos, in order. Only trusted when
    # every card has exactly one photo: otherwise the pairing could shift by
    # one and attach a flat to its neighbour's id.
    paired = len(photos) == len(cards)
    by_id = dict(photos)
    for index, item in enumerate(cards):
        if not item.listing_id and paired:
            item.listing_id = photos[index][0]
        if item.listing_id:
            item.image = by_id.get(item.listing_id)
            path = "kaufen" if item.offer_type == "buy" else "mieten"
            item.url = f"{site}/{path}/{item.listing_id}"
        else:
            item.listing_id = smg_identity(item)
        # The email has no title; the facts it does have make a readable one.
        bits = [f"{item.rooms:g} Zimmer" if item.rooms else None, "Wohnung",
                f"{item.area_m2:g} m²" if item.area_m2 else None]
        place = ", ".join(x for x in (item.street, item.place) if x)
        item.title = " ".join(b for b in bits if b) + (f" · {place}" if place else "")
    return cards


def parse_homegate(msg: EmailMessage) -> list[AlertListing]:
    return parse_smg(msg, "homegate")


def parse_message(msg: EmailMessage) -> list[AlertListing]:
    who = sender(msg)
    if COMPARIS_SENDER in who:
        return parse_comparis(msg)
    for source, (domain, _, _) in SMG_SOURCES.items():
        if domain in who:
            return parse_smg(msg, source)
    return []


def parse_bytes(raw: bytes) -> list[AlertListing]:
    return parse_message(email.message_from_bytes(raw, policy=email.policy.default))


# ─── To listings ────────────────────────────────────────────────

def to_raw(item: AlertListing) -> RawListing:
    category = category_of(item.title)
    via = f"{item.source} alert" + (f" «{item.alert_name}»" if item.alert_name else "")
    address = ", ".join(x for x in (item.street, f"{item.postcode or ''} {item.place or ''}".strip()) if x)
    known = [f"{item.rooms:g} rooms" if item.rooms else None,
             f"{item.area_m2:g} m²" if item.area_m2 else None,
             f"CHF {item.price}" if item.price else None]
    return RawListing(
        platform=item.source,
        platform_id=item.listing_id,
        title=item.title,
        # There is no ad text in an alert. Saying so explicitly keeps the
        # evaluator from reading the silence as "no balcony, no lift".
        description=(f"Imported from a {item.source.title()} alert email. Only the title, "
                     f"address, rent, rooms and living area are known ({', '.join(k for k in known if k)}); "
                     f"there is no description and at most one photo."),
        category=category,
        price=item.price or 0,
        url=item.url,
        image_url=item.image,
        postcode=item.postcode,
        location=item.place,
        rooms=item.rooms,
        living_area_m2=item.area_m2,
        image_urls=[item.image] if item.image else [],
        property_details={
            "offer_type": item.offer_type,
            "category": category,
            "address": address or None,
            "street": item.street,
            "via": via,
            "alert_name": item.alert_name,
            "features": [],
            "from_email": True,
            # A Homegate/ImmoScout24 id is what Flatfox calls smg_id. Only
            # real ids: the fallback identities start with a letter.
            "smg_id": item.listing_id if item.source in SMG_SOURCES and item.listing_id.isdigit() else None,
            "source_note": f"{item.source} alert email",
        },
    )


# ─── Mailbox ────────────────────────────────────────────────────

STATE_KEY = "mail_alert_state"
FIRST_RUN_DAYS = 3


def _load_state() -> dict:
    from dealcourier import settings

    try:
        return json.loads(settings._get(STATE_KEY) or "{}")
    except (TypeError, ValueError):
        return {}


def _save_state(state: dict) -> None:
    from dealcourier import settings

    settings._set(STATE_KEY, json.dumps(state))


def status() -> dict:
    from dealcourier.config import get_config

    cfg = get_config()
    state = _load_state()
    return {
        "configured": bool(cfg.mail_alert_user and cfg.mail_alert_password),
        "user": cfg.mail_alert_user,
        "host": cfg.mail_alert_imap_host,
        "poll_minutes": cfg.mail_alert_poll_minutes,
        "last_poll_at": state.get("last_poll_at"),
        "last_error": state.get("last_error"),
        "last_result": state.get("last_result"),
    }


def connect():
    from dealcourier.config import get_config

    cfg = get_config()
    if not (cfg.mail_alert_user and cfg.mail_alert_password):
        raise RuntimeError("mailbox not configured (mail_alert_user / mail_alert_password)")
    client = imaplib.IMAP4_SSL(cfg.mail_alert_imap_host, timeout=30)
    client.login(cfg.mail_alert_user, cfg.mail_alert_password)
    return client


def test_connection() -> dict:
    """Log in and count recent alert emails, without importing anything."""
    try:
        client = connect()
    except imaplib.IMAP4.error as e:
        return {"ok": False, "error": f"login refused: {e}. For Gmail use an App password, not the account password."}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    try:
        client.select("INBOX", readonly=True)
        since = (datetime.now() - timedelta(days=14)).strftime("%d-%b-%Y")
        counts = {}
        for name, who in (("comparis", COMPARIS_SENDER), ("homegate", HOMEGATE_SENDER),
                          ("immoscout24", SMG_SOURCES["immoscout24"][0])):
            typ, data = client.uid("search", None, "SINCE", since, "FROM", who)
            counts[name] = len(data[0].split()) if typ == "OK" and data and data[0] else 0
        return {"ok": True, "alert_emails_last_14_days": counts}
    finally:
        try:
            client.logout()
        except Exception:
            pass


def fetch_new() -> list[tuple[int, bytes]]:
    """(uid, raw message) for every alert email not processed yet.

    Read-only: the folder is opened with EXAMINE and bodies are fetched with
    BODY.PEEK, so nothing is marked read. If the folder's UIDVALIDITY changes
    (the mailbox was rebuilt), the watermark is meaningless and the last few
    days are re-read instead -- importing is idempotent, so that is safe.
    """
    state = _load_state()
    client = connect()
    try:
        typ, _ = client.select("INBOX", readonly=True)
        if typ != "OK":
            raise RuntimeError("could not open INBOX")
        validity = (client.response("UIDVALIDITY")[1] or [b""])[0]
        validity = validity.decode() if isinstance(validity, bytes) else str(validity)
        last = state.get("last_uid") if state.get("uidvalidity") == validity else None

        uids: list[int] = []
        for who in (COMPARIS_SENDER,) + tuple(domain for domain, _, _ in SMG_SOURCES.values()):
            if last is None:
                since = (datetime.now() - timedelta(days=FIRST_RUN_DAYS)).strftime("%d-%b-%Y")
                typ, data = client.uid("search", None, "SINCE", since, "FROM", who)
            else:
                typ, data = client.uid("search", None, "UID", f"{int(last) + 1}:*", "FROM", who)
            if typ == "OK" and data and data[0]:
                uids += [int(u) for u in data[0].split()]
        # "n:*" always returns the newest message even when it is below n.
        uids = sorted({u for u in uids if last is None or u > int(last)})

        messages = []
        for uid in uids:
            typ, data = client.uid("fetch", str(uid), "(BODY.PEEK[])")
            if typ == "OK" and data and isinstance(data[0], tuple):
                messages.append((uid, data[0][1]))
        state["uidvalidity"] = validity
        if messages or last is None:
            state["last_uid"] = max([u for u, _ in messages] + [int(last or 0)])
        _save_state(state)
        return messages
    finally:
        try:
            client.logout()
        except Exception:
            pass


def poll() -> dict:
    """One poll: fetch, parse, store, queue. Never raises."""
    from dealcourier import settings as app_settings
    from dealcourier.timeutil import utc_now

    result = {"emails": 0, "listings": 0, "new": 0, "price_updates": 0, "skipped": 0}
    state = _load_state()
    try:
        enabled = set(app_settings.get_enabled_shops())
        messages = fetch_new()
        items = []
        for uid, raw in messages:
            parsed = [i for i in parse_bytes(raw) if i.source in enabled]
            logger.info(f"Alert email {uid}: {len(parsed)} listing(s)")
            items += parsed
        result["emails"] = len(messages)
        result["listings"] = len(items)
        if items:
            result.update(ingest(items))
        state = _load_state()
        state["last_error"] = None
    except Exception as e:
        logger.error(f"Mail alert poll failed: {e}")
        state = _load_state()
        state["last_error"] = str(e)[:300]
    state["last_poll_at"] = utc_now().isoformat()
    state["last_result"] = result
    _save_state(state)
    return result


def ingest(items: list[AlertListing]) -> dict:
    """Store alert listings against the hunts they belong to and queue them.

    A listing goes to the first enabled home hunt that uses its source and
    whose search areas contain it. One that matches no hunt is dropped: an
    alert is often much wider than any hunt (a nationwide "all"), and a
    listing no hunt will ever judge has no place in Homes. A price update for
    a listing already stored updates it and judges it again.
    """
    from sqlalchemy import select

    from dealcourier.db.engine import get_session
    from dealcourier.db.models import Listing, SearchItem
    from dealcourier.realestate import geo, scrape
    from dealcourier.realestate.criteria import Criteria, in_any_area
    from dealcourier.scheduler import eval_queue

    counts = {"new": 0, "price_updates": 0, "skipped": 0}
    session = get_session()
    queued: list[int] = []
    try:
        hunts = [
            (h, Criteria.from_item(h)) for h in session.execute(
                select(SearchItem).where(SearchItem.kind == "property", SearchItem.enabled == True)
            ).scalars().all()
        ]
        for item in items:
            existing = session.execute(
                select(Listing).where(Listing.platform == item.source,
                                      Listing.platform_id == item.listing_id)
            ).scalar_one_or_none()
            if existing is not None:
                if item.price and item.price != existing.price:
                    details = dict(existing.property_details or {})
                    details.setdefault("price_history", []).append(
                        {"price": existing.price, "until": datetime.now().date().isoformat()})
                    existing.property_details = details
                    existing.price = item.price
                    # Judge again at the new price; `notified` is left alone
                    # so a listing already alerted is not alerted twice.
                    existing.evaluated = False
                    existing.passed_filters = None
                    existing.unpassed_at = None
                    session.commit()
                    queued.append(existing.id)
                    counts["price_updates"] += 1
                continue

            raw = to_raw(item)
            # The address is explicit, so geocode it directly instead of
            # mining free text the way tutti listings are located.
            if item.street and item.postcode:
                hit = geo.geocode(f"{item.street}, {item.postcode} {item.place or ''}".strip())
                if hit and hit.get("origin") == "address":
                    raw.latitude, raw.longitude, raw.geo_precision = hit["lat"], hit["lon"], "address"

            target = None
            for hunt, criteria in hunts:
                if item.source not in (hunt.platforms or []):
                    continue
                if criteria.offer_type != item.offer_type:
                    continue
                probe = Listing(postcode=raw.postcode, location=raw.location, title=raw.title,
                                latitude=raw.latitude, longitude=raw.longitude)
                if probe.latitude is None:
                    scrape.locate(probe)
                if in_any_area(probe.latitude, probe.longitude, criteria.areas) is False:
                    continue
                target = (hunt, criteria)
                break
            if target is None:
                counts["skipped"] += 1
                continue

            hunt, criteria = target
            raw.property_details["guaranteed"] = list(criteria.alert_guarantees)
            if "balcony" in criteria.alert_guarantees:
                raw.property_details["features"] = ["balcony"]
            seen: set[str] = set()
            ids = scrape.store(session, hunt.id, [raw], seen)
            queued += ids
            counts["new"] += len(ids)
    finally:
        session.close()
    if queued:
        eval_queue.submit(queued)
    return counts
