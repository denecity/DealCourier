"""The one contract every listing source implements (v3 roadmap §4, D12).

A connector is asked one `Query` and answers one `Result`. It never touches
the database and never raises: a failure is an error class on the result, so
the caller can pace and back off without knowing anything about the site.
What a source knows beyond the core listing fields goes into
`Sighting.attributes`, free-form.
"""

import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx

from dealcourier.config import get_config
from dealcourier.timeutil import utc_now

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
)
ERRORS = ("blocked", "format", "transient", "auth")
PRICE_PERIODS = ("once", "month", "year", "hour")
GEO_PRECISIONS = ("exact", "address", "postcode", "place")


@dataclass
class Query:
    type: str                   # text | area | feed | inbox | ids
    value: dict = field(default_factory=dict)
    filters: dict = field(default_factory=dict)  # optional pushdown


@dataclass
class Sighting:
    source: str
    source_id: str
    url: str
    title: str
    text: str = ""
    price: int | None = None
    currency: str = ""
    price_period: str = "once"
    country: str | None = None
    lat: float | None = None
    lon: float | None = None
    geo_precision: str | None = None
    postcode: str | None = None
    place: str | None = None
    address: str | None = None
    images: list[str] = field(default_factory=list)
    attributes: dict = field(default_factory=dict)
    seen_at: datetime = field(default_factory=utc_now)


@dataclass
class Result:
    sightings: list[Sighting] = field(default_factory=list)
    error: str | None = None        # one of ERRORS
    retry_after: float | None = None
    # Time spent waiting on the site, without the politeness gap, so the
    # caller can tell a slow site from a polite one.
    seconds: float = 0.0
    # Where a stateful query (an inbox) got to; the caller stores it and
    # passes it back, so the connector itself stays stateless.
    cursor: dict | None = None
    # Every id the source listed for the query, known ones included, when the
    # answer covers the query's whole scope; None when it may be partial.
    # What lets intake tell "gone" from "not asked about".
    present: set[str] | None = None


class Connector:
    name: str = ""
    country: str | None = None      # None = not tied to one country
    currency: str | None = None
    min_gap: float = 2.0            # politeness floor between requests, seconds
    max_per_hour: int = 360         # hard cap on queries, whatever the yield
    query_types: set[str] = set()
    # Mailbox-style connectors report sightings under the portal they came
    # from rather than their own name.
    sources: set[str] = set()

    def __init__(self, timeout: int | None = None):
        cfg = get_config()
        self.sources = self.sources or {self.name}
        self.logger = logging.getLogger(f"dealcourier.connectors.{self.name}")
        self._client = httpx.Client(
            timeout=timeout or cfg.request_timeout_seconds,
            headers={"User-Agent": BROWSER_UA, "Accept-Language": "de-CH,de;q=0.9,en;q=0.8"},
            follow_redirects=True,
        )
        self._last_request = 0.0
        self._fill: float | None = None
        self._fills_seen = 0

    @classmethod
    def configured(cls) -> bool:
        """Whether this connector has what it needs to run (credentials, a
        mailbox); one that does not is off rather than failing every query."""
        return True

    def fetch(self, query: Query) -> Result:
        if query.type not in self.query_types:
            raise ValueError(f"{self.name} does not answer {query.type} queries")
        self._error = self._retry_after = None
        self._seconds = 0.0
        self._cursor = self._present = None
        try:
            sightings = self._fetch(query)
        except Exception as e:
            # A parser tripping over an unexpected shape is a format change.
            self._fail("format", f"{query.type} query failed: {e!r}")
            sightings = []
        self._check_drift(sightings)
        return Result(sightings, self._error, self._retry_after, round(self._seconds, 3),
                      self._cursor, None if self._error else self._present)

    def _fetch(self, query: Query) -> list[Sighting]:
        raise NotImplementedError

    def sighting(self, **fields) -> Sighting:
        return Sighting(source=self.name, country=self.country, currency=self.currency or "", **fields)

    def _fail(self, error: str, message: str, retry_after: float | None = None) -> None:
        self.logger.warning(f"{self.name}: {message}")
        self._error = error
        self._retry_after = retry_after or self._retry_after

    def _get(self, url: str, quiet: bool = False, **kwargs) -> httpx.Response | None:
        return self._request("GET", url, quiet, **kwargs)

    def _request(self, method: str, url: str, quiet: bool = False, **kwargs) -> httpx.Response | None:
        """A request with the gap honoured between requests, or None on failure.

        The gap is enforced here rather than by the caller so a connector that
        makes several requests per query (flatfox: pins, then detail batches)
        cannot burst. `quiet` is for probes where a 404 is an expected
        answer: not logged, not an error. Anything else still is.
        """
        wait = self.min_gap - (time.monotonic() - self._last_request)
        if self._last_request and wait > 0:
            time.sleep(wait)
        started = time.monotonic()
        try:
            response = self._client.request(method, url, **kwargs)
            response.raise_for_status()
            return response
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            if not (quiet and status == 404):
                error = ("auth" if status in (401, 407) else "blocked" if status in (403, 429)
                         else "transient" if status >= 500 or status == 408 else "format")
                retry = e.response.headers.get("Retry-After", "")
                self._fail(error, f"{status} for {url[:120]}",
                           float(retry) if retry.isdigit() else None)
            return None
        except httpx.HTTPError as e:
            self._fail("transient", f"request failed: {url[:120]} — {e!r}")
            return None
        finally:
            self._last_request = time.monotonic()
            self._seconds += self._last_request - started

    def _check_drift(self, sightings: list[Sighting]) -> None:
        """Report a sharp drop in filled core fields as a format error.

        A site that changes its markup rarely fails outright; it keeps
        answering with listings that have lost their title or price. Compared
        against this connector's own running average, since what is normal
        differs per source (mail alerts often lack a price).
        """
        if len(sightings) < 5:
            return
        filled = sum(bool(s.title) + (s.price is not None) + bool(s.postcode or s.place or s.lat)
                     for s in sightings) / (3 * len(sightings))
        if self._fills_seen >= 3 and filled < self._fill / 2:
            self._fail("format", f"core fields filled for {filled:.0%} of sightings, usually {self._fill:.0%}")
        self._fill = filled if self._fill is None else 0.8 * self._fill + 0.2 * filled
        self._fills_seen += 1

    def close(self) -> None:
        self._client.close()


# ─── Text parsing ───────────────────────────────────────────────
# Shared by every connector that only has free text (tutti, alert emails) and
# as a fallback for the structured ones when a field is missing.

FREE_MARKERS = ("gratis", "zu verschenken", "geschenkt", "free", "kostenlos")
_AMOUNT = re.compile(r"(\d{1,3}(?:['’ ,]\d{3})+|\d+)")
_ROOMS = re.compile(
    # "2-1/2 Zimmer" first, or the "2" after the slash would win.
    r"(\d{1,2}\s*-?\s*1/2|\d{1,2}(?:[.,][05])?|\d{1,2}\s*½)\s*[-\s]?\s*"
    r"(?:zimmer|zi\b|zi\.|pi[eè]ces?|pcs|locali|rooms?\b)",
    re.IGNORECASE,
)
_AREA = re.compile(r"(\d{2,4}(?:[.,]\d)?)\s*(?:m2|m²|qm|m\^2|sqm)\b", re.IGNORECASE)


def parse_price(text) -> int | None:
    """'250.-', "1'500.-", 'CHF 1,845', '1’890.– pro Monat' -> int.

    0 for the free markers, None when there is no amount at all.
    """
    if text is None or not str(text).strip():
        return None
    text = str(text)
    if any(marker in text.lower() for marker in FREE_MARKERS):
        return 0
    match = _AMOUNT.search(text)
    return int(re.sub(r"\D", "", match.group(1))) if match else None


def parse_rooms(text: str | None) -> float | None:
    match = _ROOMS.search(text or "")
    if not match:
        return None
    raw = match.group(1).replace(",", ".").replace(" ", "")
    if raw.endswith("1/2"):
        raw = str(int(raw[:-3].rstrip("-")) + 0.5)
    elif raw.endswith("½"):
        raw = str(int(raw[:-1]) + 0.5) if raw[:-1] else "0.5"
    rooms = float(raw)
    # "1 Zimmer" in a 200-word ad about a 4.5-room flat is common; anything
    # outside a plausible dwelling is a parse of something else.
    return rooms if 1 <= rooms <= 15 else None


def parse_area(text: str | None) -> float | None:
    for match in _AREA.finditer(text or ""):
        area = float(match.group(1).replace(",", "."))
        # Balconies and cellars are quoted in m² too; a living area below 12 m²
        # is one of those.
        if 12 <= area <= 1500:
            return area
    return None


_BUY_WORDS = re.compile(r"\b(zu verkaufen|verkaufe|kaufpreis|eigentumswohnung|à vendre)\b", re.I)
_ROOM_WORDS = re.compile(r"\b(wg|wg-zimmer|zimmer in|untermiete zimmer|colocation|chambre)\b", re.I)
_HOUSE_WORDS = re.compile(r"\b(einfamilienhaus|reihenhaus|haus\b|maison|villa|chalet)", re.I)


def classify(text: str, price: int) -> tuple[str, str]:
    """(offer_type, category) of a home from free text and price."""
    offer = "buy" if _BUY_WORDS.search(text) or price >= 50_000 else "rent"
    if _ROOM_WORDS.search(text):
        return offer, "room"
    if _HOUSE_WORDS.search(text):
        return offer, "house"
    return offer, "apartment"


def auction_end(value: str | None, has_buy_now: bool) -> tuple[datetime | None, bool]:
    """(end as naive UTC, keep?) of an auction ending at `value`.

    A long-running auction is wanted on the radar early, but not one ending
    later than anyone would act on (`ricardo_auction_max_hours`, named
    before eBay had auctions here too). A hybrid is exempt:
    its buy-now price stays available whatever the auction does. A pure
    auction without an end cannot be judged and is dropped.
    """
    try:
        end = datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None
    except (TypeError, ValueError):
        end = None
    if end is not None:
        end = end.astimezone(timezone.utc).replace(tzinfo=None)
    if has_buy_now:
        return end, True
    if end is None:
        return None, False
    limit = get_config().ricardo_auction_max_hours
    return end, not limit or (end - utc_now()).total_seconds() / 3600 <= limit


def iso(value: str | None) -> str | None:
    """A source timestamp as ISO text, or None if it does not parse.
    Attributes stay JSON-serialisable, so timestamps travel as text."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat()
    except (TypeError, ValueError):
        return None
