"""Shared plumbing for real-estate sources.

A property source is not a keyword scraper. It is asked "what is listed in
this area that could match these criteria", once per area per cycle, and
returns normalised `RawListing`s with the property fields filled in. Sources
never raise: a failure is logged and yields an empty list, like the goods
scrapers.
"""

import logging
import re
import time
from abc import ABC, abstractmethod

import httpx

from dealcourier.realestate.criteria import Area, Criteria
from dealcourier.scrapers.base import RawListing

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
)


class PropertySource(ABC):
    platform: str = ""
    delay: float = 2.0

    def __init__(self, timeout: int = 30):
        self.logger = logging.getLogger(f"dealcourier.realestate.{self.platform}")
        self._client = httpx.Client(
            timeout=timeout,
            headers={
                "User-Agent": BROWSER_UA,
                "Accept-Language": "de-CH,de;q=0.9,en;q=0.8",
            },
            follow_redirects=True,
        )
        self._last_request = 0.0

    def _get(self, url: str, quiet: bool = False, **kwargs) -> httpx.Response | None:
        """GET with the source's delay honoured between requests.

        The delay is enforced here rather than by the caller so a source that
        makes several requests per area (flatfox: pins, then detail batches)
        cannot accidentally burst. `quiet` is for probes whose failure is an
        expected answer, not a problem worth a warning.
        """
        wait = self.delay - (time.monotonic() - self._last_request)
        if self._last_request and wait > 0:
            time.sleep(wait)
        try:
            response = self._client.get(url, **kwargs)
            self._last_request = time.monotonic()
            response.raise_for_status()
            return response
        except httpx.HTTPError as e:
            self._last_request = time.monotonic()
            log = self.logger.debug if quiet else self.logger.warning
            log(f"{self.platform} request failed: {url[:120]} — {e}")
            return None

    @abstractmethod
    def search_area(self, area: Area, criteria: Criteria, seen: set[str]) -> list[RawListing]:
        """Listings in `area` that could match. `seen` holds platform ids
        already stored, so a source with a cheap index step (flatfox pins) can
        skip fetching detail it already has."""

    def close(self) -> None:
        self._client.close()


# ─── Text parsing ───────────────────────────────────────────────
# Shared by every source that only has free text (tutti) and as a fallback for
# the structured ones when a field is missing.

_ROOMS = re.compile(
    # "2-1/2 Zimmer" first, or the "2" after the slash would win.
    r"(\d{1,2}\s*-?\s*1/2|\d{1,2}(?:[.,]5)?|\d{1,2}\s*½)\s*[-\s]?\s*"
    r"(?:zimmer|zi\b|zi\.|pièces|pieces|pcs|locali|rooms?\b)",
    re.IGNORECASE,
)
_AREA = re.compile(r"(\d{2,4}(?:[.,]\d)?)\s*(?:m2|m²|qm|m\^2|sqm)\b", re.IGNORECASE)
_PRICE_NUMBER = re.compile(r"(\d{1,3}(?:['’ ]\d{3})+|\d+)(?:[.,]\d{2}|\.-|\.–)?")


def parse_rooms(text: str | None) -> float | None:
    if not text:
        return None
    match = _ROOMS.search(text)
    if not match:
        return None
    raw = match.group(1).replace(",", ".").replace(" ", "")
    if raw.endswith("1/2"):
        raw = str(int(raw[:-3].rstrip("-")) + 0.5)
    elif raw.endswith("½"):
        raw = str(int(raw[:-1]) + 0.5) if raw[:-1] else "0.5"
    try:
        rooms = float(raw)
    except ValueError:
        return None
    # "1 Zimmer" in a 200-word ad about a 4.5-room flat is common; anything
    # outside a plausible dwelling is a parse of something else.
    return rooms if 1 <= rooms <= 15 else None


def parse_area(text: str | None) -> float | None:
    if not text:
        return None
    for match in _AREA.finditer(text):
        try:
            area = float(match.group(1).replace(",", "."))
        except ValueError:
            continue
        # Balconies and cellars are quoted in m² too; a living area below 12 m²
        # is one of those.
        if 12 <= area <= 1500:
            return area
    return None


def parse_rent(text: str | None) -> int | None:
    """'1'890.- pro Monat', 'CHF 2’450.–/Mt.', '2450' -> int. None if absent."""
    if not text:
        return None
    match = _PRICE_NUMBER.search(text.replace("CHF", ""))
    if not match:
        return None
    digits = re.sub(r"\D", "", match.group(1))
    return int(digits) if digits else None
