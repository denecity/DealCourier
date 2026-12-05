"""Listings from Homegate, ImmoScout24 and Comparis alert emails.

Those portals block automated access (DataDome), but all of them send
saved-search alerts by email. This connector reads them from a dedicated
mailbox over IMAP (one `inbox` query) and turns each listing card into a
sighting reported under the portal it came from.

What an alert carries (checked against real samples, 2026-10-08):

* Homegate / ImmoScout24 (both SMG, same template): the listing id (in the
  link or the photo URL), street address, m², rooms, rent and one photo. The
  id is the one Flatfox stores as `smg_id`, so an alert can be linked exactly
  to a full Flatfox record when one exists.
* Comparis: title, rent, street address, rooms, m², usually one photo, and a
  redirect link that works in a browser but not for scripts. Two sections: new
  listings and "updated price". Cards sometimes lack m², rooms or price.

None has the description, the gallery or the floor.

The mailbox is only ever read: no message is deleted, moved or marked read.
Progress is a UID cursor the caller keeps and passes back.
"""

import email
import email.policy
import hashlib
import html
import imaplib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.message import EmailMessage

from dealcourier.config import get_config
from dealcourier.connectors.base import (
    Connector, Query, Sighting, classify, parse_area, parse_price, parse_rooms,
)

COMPARIS_SENDER = "comparis.ch"
FIRST_RUN_DAYS = 3

SMG_SOURCES = {
    # source: (sender domain, site)
    "homegate": ("homegate.ch", "https://www.homegate.ch"),
    "immoscout24": ("immoscout24.ch", "https://www.immoscout24.ch"),
}
SENDERS = {"comparis": COMPARIS_SENDER, **{s: d for s, (d, _) in SMG_SOURCES.items()}}


@dataclass
class AlertListing:
    """One card as read from an email, before it becomes a sighting."""

    source: str                     # comparis | homegate | immoscout24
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


def parse_address(text: str) -> tuple[str | None, str | None, str | None]:
    """'Nordstrasse 274, 8037 Zürich' / 'Avenue de Cour 12 | 1007 Lausanne' /
    '8121 Benglen' -> (street, plz, place)."""
    text = text.strip().strip("|").strip()
    parts = [p.strip() for p in re.split(r"\s*[|,]\s*", text) if p.strip()]
    for i in range(len(parts) - 1, -1, -1):
        match = _PLZ_PLACE.search(parts[i])
        if match:
            return ", ".join(parts[:i]) or None, match.group(1), match.group(2).strip()
    return text or None, None, None


def read_fact(item: AlertListing, line: str) -> None:
    """Fill the price, address, rooms or area a card line states."""
    rooms, area = parse_rooms(line), parse_area(line)
    if line.upper().startswith("CHF"):
        item.price = item.price or parse_price(line)
    elif _PLZ_PLACE.search(line) and rooms is None and area is None:
        if item.postcode is None:
            item.street, item.postcode, item.place = parse_address(line)
    else:
        item.rooms = item.rooms or rooms
        item.area_m2 = item.area_m2 or area


def category_of(title: str) -> str:
    return "other" if _NOT_A_HOME.search(title) else classify(title, 0)[1]


def body(msg: EmailMessage, content_type: str) -> str:
    for part in msg.walk():
        if part.get_content_type() == content_type:
            try:
                return part.get_content()
            except (LookupError, UnicodeDecodeError):
                return (part.get_payload(decode=True) or b"").decode("utf-8", errors="replace")
    return ""


def is_card(item: AlertListing) -> bool:
    # Footer links (manage alerts, post an ad, the sign-off with the portal's
    # own address) are followed by text that looks like a card too. A real
    # card has a place and at least one fact.
    return bool(item.postcode and (item.price or item.rooms or item.area_m2))


# ─── Comparis ───────────────────────────────────────────────────

_DISPATCH = re.compile(r"^<(https://[a-z]+\.comparis\.ch/comparis/dispatcher/go\?cgid=[^>\s]+)>$")
_IMG = re.compile(r"<img\b[^>]*>", re.I)
_SRC, _ALT = re.compile(r'src="([^"]*)"', re.I), re.compile(r'alt="([^"]*)"', re.I)
_CLOSERS = ("contact", "kontakt", "manage", "delete")


def comparis_identity(item: AlertListing) -> str:
    """Comparis gives no listing id, and its link ids differ per email. The
    card itself is the identity -- without the price, so a price update maps
    onto the listing it updates."""
    key = "|".join(str(x or "").lower().strip() for x in
                   (item.postcode, item.street, item.rooms, item.area_m2, item.title[:60]))
    return "c" + hashlib.sha1(key.encode()).hexdigest()[:16]


def parse_comparis(msg: EmailMessage) -> list[AlertListing]:
    text = body(msg, "text/plain")
    lines = [fix_mojibake(line.strip()) for line in text.splitlines() if line.strip()]

    alert = next((m.group(1).strip() for m in (
        re.match(r"(?:Your search alert|Ihr Suchabo|Ihr Suchauftrag|Votre alerte)\s+(.+)", line, re.I)
        for line in lines) if m), None)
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
        match = _DISPATCH.match(lines[i])
        # A card starts with the link followed by its title; the link also
        # closes the card ("Contact seller <link>"), which is followed by
        # another link or a footer instead.
        if not (match and i + 1 < len(lines) and not _DISPATCH.match(lines[i + 1])
                and not lines[i + 1].lower().startswith(_CLOSERS)):
            i += 1
            continue
        item = AlertListing(source="comparis", listing_id="", title=lines[i + 1], url=match.group(1),
                            alert_name=alert, offer_type=offer, price_update=i > update_from)
        j = i + 2
        while j < len(lines) and not _DISPATCH.match(lines[j]) \
                and not lines[j].lower().startswith(("contact seller", "anbieter kontaktieren", "contacter")):
            read_fact(item, lines[j])
            j += 1
        i = j
        # Each card appears twice (desktop + mobile).
        if item.url not in seen_links and is_card(item):
            seen_links.add(item.url)
            item.listing_id = comparis_identity(item)
            cards.append(item)

    # Photos: the HTML carries one image per card with the title as alt text,
    # in card order. Placeholders mean "no photo".
    images: list[tuple[str, str]] = []
    for tag in _IMG.findall(body(msg, "text/html")):
        src, alt = _SRC.search(tag), _ALT.search(tag)
        if src and alt and ("datacollect" in src.group(1) or "empty-state" in src.group(1)):
            images.append((fix_mojibake(html.unescape(alt.group(1))).strip(), src.group(1)))
    used: set[int] = set()
    for card in cards:
        for k, (alt, url) in enumerate(images):
            if k not in used and alt == card.title:
                used.add(k)
                card.image = None if "empty-state" in url else url
                break
    return cards


# ─── Homegate and ImmoScout24 (SMG) ─────────────────────────────
# Both portals belong to SMG and send the same alert template. They also share
# listing ids -- the same photo is served by both image hosts under the same
# id -- which is what Flatfox records as `smg_id`, so a flat seen through any
# of the three is recognised as one.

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
    site = SMG_SOURCES[source][1]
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
        item = AlertListing(source=source, listing_id="", title="", url=line,
                            alert_name=alert, price_update=is_update)
        for f in nonblank[i + 1:i + 7]:
            if _CARD_LINK.match(f) or _FOOTER.match(f):
                break
            read_fact(item, f)
        if not is_card(item):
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
            item.url = f"{site}/{'kaufen' if item.offer_type == 'buy' else 'mieten'}/{item.listing_id}"
        else:
            item.listing_id = smg_identity(item)
        # The email has no title; the facts it does have make a readable one.
        bits = [f"{item.rooms:g} Zimmer" if item.rooms else None, "Wohnung",
                f"{item.area_m2:g} m²" if item.area_m2 else None]
        place = ", ".join(x for x in (item.street, item.place) if x)
        item.title = " ".join(b for b in bits if b) + (f" · {place}" if place else "")
    return cards


def parse_bytes(raw: bytes) -> list[AlertListing]:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    who = (msg.get("From") or "").lower()
    if COMPARIS_SENDER in who:
        return parse_comparis(msg)
    for source, (domain, _) in SMG_SOURCES.items():
        if domain in who:
            return parse_smg(msg, source)
    return []


def to_sighting(item: AlertListing) -> Sighting:
    category = category_of(item.title)
    known = [f"{item.rooms:g} rooms" if item.rooms else None,
             f"{item.area_m2:g} m²" if item.area_m2 else None,
             f"CHF {item.price}" if item.price else None]
    return Sighting(
        source=item.source, source_id=item.listing_id, url=item.url, title=item.title,
        # There is no ad text in an alert. Saying so explicitly keeps the
        # evaluator from reading the silence as "no balcony, no lift".
        text=(f"Imported from a {item.source.title()} alert email. Only the title, "
              f"address, rent, rooms and living area are known ({', '.join(k for k in known if k)}); "
              f"there is no description and at most one photo."),
        price=item.price, currency="CHF", country="CH",
        price_period="month" if item.offer_type == "rent" else "once",
        postcode=item.postcode, place=item.place,
        address=", ".join(x for x in (item.street, f"{item.postcode or ''} {item.place or ''}".strip()) if x) or None,
        images=[item.image] if item.image else [],
        attributes={
            "offer_type": item.offer_type, "category": category,
            "rooms": item.rooms, "living_area_m2": item.area_m2,
            "street": item.street,
            "via": f"{item.source} alert" + (f" «{item.alert_name}»" if item.alert_name else ""),
            "alert_name": item.alert_name, "price_update": item.price_update,
            "features": [], "from_email": True,
            # A Homegate/ImmoScout24 id is what Flatfox calls smg_id. Only
            # real ids: the fallback identities start with a letter.
            "smg_id": item.listing_id if item.source in SMG_SOURCES and item.listing_id.isdigit() else None,
            "source_note": f"{item.source} alert email",
        },
    )


class Mailbox(Connector):
    name = "mailbox"
    country = None      # alert emails are from Swiss portals, but a mailbox is not a country
    query_types = {"inbox"}
    sources = set(SENDERS)
    # Alerts arrive within minutes of a listing going up: every minute while
    # they keep coming, backing off to the five-minute ceiling when quiet.
    min_gap, max_per_hour = 60.0, 60

    @classmethod
    def configured(cls) -> bool:
        cfg = get_config()
        return bool(cfg.mail_alert_user and cfg.mail_alert_password)

    def connect(self):
        cfg = get_config()
        if not self.configured():
            raise RuntimeError("mailbox not configured (mail_alert_user / mail_alert_password)")
        client = imaplib.IMAP4_SSL(cfg.mail_alert_imap_host, timeout=30)
        client.login(cfg.mail_alert_user, cfg.mail_alert_password)
        return client

    def test(self) -> dict:
        """Log in and count recent alert emails, without reading any."""
        try:
            client = self.connect()
        except imaplib.IMAP4.error as e:
            return {"ok": False, "error": f"login refused: {e}. For Gmail use an App password, not the account password."}
        except Exception as e:
            return {"ok": False, "error": str(e)}
        try:
            client.select("INBOX", readonly=True)
            since = (datetime.now() - timedelta(days=14)).strftime("%d-%b-%Y")
            counts = {}
            for name, who in SENDERS.items():
                typ, data = client.uid("search", None, "SINCE", since, "FROM", who)
                counts[name] = len(data[0].split()) if typ == "OK" and data and data[0] else 0
            return {"ok": True, "alert_emails_last_14_days": counts}
        finally:
            _logout(client)

    def _fetch(self, query: Query) -> list[Sighting]:
        """Every listing in alert emails past the cursor.

        Read-only: the folder is opened with EXAMINE and bodies are fetched
        with BODY.PEEK, so nothing is marked read. If the folder's UIDVALIDITY
        changes (the mailbox was rebuilt), the cursor is meaningless and the
        last few days are re-read instead -- importing is idempotent.
        """
        cursor = dict(query.value.get("cursor") or {})
        try:
            client = self.connect()
        except imaplib.IMAP4.error as e:
            self._fail("auth", f"login refused: {e}")
            return []
        except (OSError, RuntimeError) as e:
            self._fail("auth" if isinstance(e, RuntimeError) else "transient", str(e))
            return []
        try:
            typ, _ = client.select("INBOX", readonly=True)
            if typ != "OK":
                self._fail("transient", "could not open INBOX")
                return []
            validity = (client.response("UIDVALIDITY")[1] or [b""])[0]
            validity = validity.decode() if isinstance(validity, bytes) else str(validity)
            last = cursor.get("last_uid") if cursor.get("uidvalidity") == validity else None

            uids: list[int] = []
            for who in SENDERS.values():
                if last is None:
                    since = (datetime.now() - timedelta(days=FIRST_RUN_DAYS)).strftime("%d-%b-%Y")
                    typ, data = client.uid("search", None, "SINCE", since, "FROM", who)
                else:
                    typ, data = client.uid("search", None, "UID", f"{int(last) + 1}:*", "FROM", who)
                if typ == "OK" and data and data[0]:
                    uids += [int(u) for u in data[0].split()]
            # "n:*" always returns the newest message even when it is below n.
            uids = sorted({u for u in uids if last is None or u > int(last)})

            sightings: list[Sighting] = []
            for uid in uids:
                typ, data = client.uid("fetch", str(uid), "(BODY.PEEK[])")
                if typ == "OK" and data and isinstance(data[0], tuple):
                    cards = parse_bytes(data[0][1])
                    self.logger.info(f"Alert email {uid}: {len(cards)} listing(s)")
                    sightings += [to_sighting(c) for c in cards]
            self._cursor = {"uidvalidity": validity, "last_uid": max(uids + [int(last or 0)]),
                            "emails": len(uids)}
            return sightings
        except (imaplib.IMAP4.error, OSError) as e:
            # The cursor stays where it was, so nothing is skipped.
            self._fail("transient", f"mailbox read failed: {e!r}")
            return []
        finally:
            _logout(client)


def _logout(client) -> None:
    try:
        client.logout()
    except Exception:
        pass
