"""The alert mailbox's cursor state and polling.

Reading and parsing the emails is the `mailbox` connector's job
(connectors/mailbox.py) and storing them is intake's; this keeps the cursor in
the settings table and runs one poll, which is the scheduler's inbox query.
"""

import json
import logging

from dealcourier.connectors import Query
from dealcourier.connectors.mailbox import Mailbox

logger = logging.getLogger("dealcourier.realestate.mailalerts")

STATE_KEY = "mail_alert_state"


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
        "last_poll_at": state.get("last_poll_at"),
        "last_error": state.get("last_error"),
        "last_result": state.get("last_result"),
    }


def poll(mailbox: Mailbox | None = None) -> dict:
    """One poll: fetch, store, queue. Never raises. Returns the counts plus
    the connector's `error` class and `seconds`, for the action log."""
    from dealcourier import settings as app_settings
    from dealcourier.timeutil import utc_now

    result = {"emails": 0, "listings": 0, "new": 0, "price_updates": 0, "skipped": 0}
    state = _load_state()
    connector = mailbox or Mailbox()
    answer = connector.fetch(Query("inbox", {"cursor": state}))
    if mailbox is None:
        connector.close()
    enabled = set(app_settings.get_enabled_shops())
    sightings = [s for s in answer.sightings if s.source in enabled]
    result["listings"] = len(sightings)
    if answer.cursor:
        result["emails"] = answer.cursor.pop("emails", 0)
        state.update(answer.cursor)
        _save_state(state)
    try:
        if sightings:
            result.update(ingest(sightings))
        error = f"{answer.error} error reading the mailbox (details in the log)" if answer.error else None
    except Exception as e:
        logger.error(f"Mail alert import failed: {e}")
        error = str(e)[:300]
    state = _load_state()
    state["last_error"] = error
    state["last_poll_at"] = utc_now().isoformat()
    matched = result.pop("matched", {})
    state["last_result"] = result
    _save_state(state)
    return {**result, "matched": matched, "error": answer.error or ("format" if error else None), "seconds": answer.seconds}


def ingest(sightings: list) -> dict:
    """Store alert sightings through intake, which matches each one to every
    enabled home hunt that uses its source and whose areas contain it.

    One that matches no hunt is not stored: an alert is often much wider than
    any hunt (a nationwide "all"), and a listing no hunt will ever judge has
    no place in Homes. A known listing at a new price gets a price event;
    it is not judged again (D10).
    """
    from sqlalchemy import select

    from dealcourier import intake
    from dealcourier.db.engine import get_session
    from dealcourier.db.models import Listing, SearchItem
    from dealcourier.pipeline.config import Criteria

    session = get_session()
    try:
        homes = list(session.scalars(select(SearchItem).where(
            SearchItem.enabled == True, SearchItem.property_criteria.is_not(None))))
        covers = intake.area_matchers(homes)
        known = {(l.source, l.source_id): l.price for l in session.scalars(select(Listing).where(
            Listing.source_id.in_([s.source_id for s in sightings])))}
        counts = {"price_updates": 0, "skipped": 0}
        wanted = []
        for s in sightings:
            if (s.source, s.source_id) in known:
                counts["price_updates"] += bool(s.price and s.price != known[s.source, s.source_id])
                wanted.append(s)
                continue
            intake.locate(s)
            covering = [h for h in homes if covers[h.id](s)]
            if not covering:
                counts["skipped"] += 1
                continue
            # What the hunts' alert filters already guarantee.
            guaranteed = {g for h in covering for g in Criteria.from_item(h).alert_guarantees}
            s.attributes["guaranteed"] = sorted(guaranteed)
            if "balcony" in guaranteed:
                s.attributes["features"] = ["balcony"]
            wanted.append(s)
    finally:
        session.close()
    matched = intake.submit(intake.Batch(wanted, Query("inbox"), source="mailbox")).result()
    counts["new"] = sum(len(ids) for ids in matched.values())
    counts["matched"] = matched
    return counts
