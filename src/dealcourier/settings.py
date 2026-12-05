"""Runtime settings stored in the database.

Distinct from `config.py`, which owns the YAML file: these are values the app
changes at runtime and must remember across restarts (the schedule's pause,
the shop on/off toggles).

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

# Second-hand marketplaces, searched by keyword term.
GOODS_PLATFORMS = ["tutti", "ricardo", "anibis", "ebay", "kleinanzeigen"]
# Real-estate sources, searched by place + criteria. tutti appears in both: its
# realEstate category is reached through the same scraper.
PROPERTY_PLATFORMS = ["flatfox", "immostreet", "realadvisor", "immobilier", "tutti",
                      "comparis", "homegate", "immoscout24"]
# Fed by alert emails rather than scraped: the mailbox connector is their only
# way in.
MAIL_PLATFORMS = ["comparis", "homegate", "immoscout24"]
ALL_PLATFORMS = ["tutti", "ricardo", "anibis", "ebay", "kleinanzeigen", "flatfox",
                 "immostreet", "realadvisor", "immobilier", "comparis", "homegate", "immoscout24"]

ENABLED_SHOPS_KEY = "enabled_shops"
# Which platforms existed when the toggles were last saved. The enabled list
# alone cannot tell "switched off" from "did not exist yet", so without this a
# platform added in an update would arrive disabled on every existing install.
KNOWN_SHOPS_KEY = "known_shops"
SCHEDULE_PAUSED_KEY = "schedule_paused"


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
    try:
        known = json.loads(_get(KNOWN_SHOPS_KEY) or "null")
    except (TypeError, ValueError):
        known = None
    # Installs that saved toggles before the setting existed knew exactly the
    # original three.
    if not isinstance(known, list):
        known = ["tutti", "ricardo", "anibis"]
    return [p for p in ALL_PLATFORMS if p in stored or p not in known]


def set_enabled_shops(platforms: list[str]) -> list[str]:
    """Persist the enabled platforms; returns the normalised list."""
    enabled = [p for p in ALL_PLATFORMS if p in platforms]
    _set(ENABLED_SHOPS_KEY, json.dumps(enabled))
    _set(KNOWN_SHOPS_KEY, json.dumps(ALL_PLATFORMS))
    return enabled


# ─── Schedule paused ──────────────────────────────────────

def get_schedule_paused() -> bool:
    """Whether the user paused the schedule. Persisted, because a paused
    scheduler that silently resumed on reboot would be worse than no pause."""
    return _get(SCHEDULE_PAUSED_KEY) == "1"


def set_schedule_paused(paused: bool) -> None:
    _set(SCHEDULE_PAUSED_KEY, "1" if paused else "0")
