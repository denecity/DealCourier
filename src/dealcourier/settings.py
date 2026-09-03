"""Runtime settings stored in the database.

Distinct from `config.py`, which owns the YAML file: these are values the app
changes at runtime and must remember across restarts (the scrape interval, the
shop on/off toggles).

This module exists so the scheduler doesn't have to import from a web router.
It previously did (`from dealcourier.web.routers.config import
get_globally_enabled_shops`), which made the background-job layer depend on the
HTTP layer and forced that import to be function-local to dodge a circular
import. Both layers now depend on this instead.
"""

import json
import logging

from dealcourier.db.engine import get_session
from dealcourier.db.models import Setting

logger = logging.getLogger("dealcourier.settings")

ALL_PLATFORMS = ["tutti", "ricardo", "anibis"]

ENABLED_SHOPS_KEY = "enabled_shops"
SCRAPE_INTERVAL_KEY = "scrape_interval_minutes"
SCHEDULE_PAUSED_KEY = "schedule_paused"
DEAL_FILTERS_KEY = "deal_filters"


def _get(key: str) -> str | None:
    session = get_session()
    try:
        row = session.get(Setting, key)
        return row.value if row else None
    finally:
        session.close()


def _set(key: str, value: str) -> None:
    """Write a setting, raising if it doesn't stick.

    Deliberately not swallowing the exception. It used to log and return, so a
    write lost to SQLite contention looked identical to a successful one all the
    way up to the API, which answered "updated" either way. The caller now gets
    to decide, and the user gets told.
    """
    session = get_session()
    try:
        row = session.get(Setting, key)
        if row is None:
            session.add(Setting(key=key, value=value))
        else:
            row.value = value
        session.commit()
    except Exception as e:
        session.rollback()
        logger.error(f"Failed to persist setting {key}: {e}")
        raise
    finally:
        session.close()


# ─── Enabled shops ──────────────────────────────────────

def get_enabled_shops() -> list[str]:
    """Platforms enabled globally. Defaults to all when never configured."""
    raw = _get(ENABLED_SHOPS_KEY)
    if raw is None:
        return ALL_PLATFORMS[:]
    try:
        stored = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning(f"Corrupt {ENABLED_SHOPS_KEY} setting, falling back to all shops")
        return ALL_PLATFORMS[:]
    return [p for p in ALL_PLATFORMS if p in stored]


def set_enabled_shops(platforms: list[str]) -> list[str]:
    """Persist the enabled platforms; returns the normalised list."""
    enabled = [p for p in ALL_PLATFORMS if p in platforms]
    _set(ENABLED_SHOPS_KEY, json.dumps(enabled))
    return enabled


# ─── Scrape interval ──────────────────────────────────────

def get_scrape_interval() -> int | None:
    """Persisted scrape interval in minutes, or None if never set from the UI."""
    raw = _get(SCRAPE_INTERVAL_KEY)
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def set_scrape_interval(minutes: int) -> None:
    _set(SCRAPE_INTERVAL_KEY, str(minutes))


# ─── Schedule paused ──────────────────────────────────────

def get_schedule_paused() -> bool:
    """Whether the user paused the schedule. Persisted, because a paused
    scheduler that silently resumed on reboot would be worse than no pause."""
    return _get(SCHEDULE_PAUSED_KEY) == "1"


def set_schedule_paused(paused: bool) -> None:
    _set(SCHEDULE_PAUSED_KEY, "1" if paused else "0")


# ─── Deal filters ──────────────────────────────────────────

def get_deal_filters() -> dict | None:
    """The Deals screen's filter state, or None when never saved.

    Stored server-side rather than in the browser because the dashboard is
    reached from more than one origin -- the LAN address and the public
    hostname -- and localStorage does not cross that boundary. Setting up a
    view on the desktop and finding the defaults on the phone reads as the
    filters not persisting at all.

    Opaque to the server: the shape belongs to the frontend, and validating it
    here would mean editing Python every time a filter is added.
    """
    raw = _get(DEAL_FILTERS_KEY)
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning(f"Corrupt {DEAL_FILTERS_KEY} setting, ignoring it")
        return None
    return value if isinstance(value, dict) else None


def set_deal_filters(filters: dict) -> None:
    _set(DEAL_FILTERS_KEY, json.dumps(filters))
