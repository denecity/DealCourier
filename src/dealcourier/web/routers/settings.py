"""Global settings: config.yaml fields, theme, shops, mailbox, alerts, places."""

import logging

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy import func, select

from dealcourier import settings as app_settings
from dealcourier import geo, users
from dealcourier.db.engine import get_session
from dealcourier.db import hunts
from dealcourier.db.models import Place, PushDevice, SearchItem
from dealcourier.web.auth import current_user_id, require_admin

logger = logging.getLogger("dealcourier.web.settings")

router = APIRouter(tags=["settings"])


class ThemeUpdate(BaseModel):
    theme: str


@router.get("/theme")
def get_theme():
    """The dashboard theme, from config.yaml — the cross-browser source of truth."""
    from dealcourier.config import DEFAULT_THEME, VALID_THEMES, get_config

    theme = (get_config().theme or "").strip()
    return {
        "theme": theme if theme in VALID_THEMES else DEFAULT_THEME,
        "valid": list(VALID_THEMES),
    }


@router.put("/theme")
def update_theme(data: ThemeUpdate):
    """Persist the picked theme to config.yaml so it follows the user around."""
    from dealcourier.config import VALID_THEMES, set_config_value

    theme = data.theme.strip()
    if theme not in VALID_THEMES:
        return {"error": f"Unknown theme '{theme}'"}

    try:
        set_config_value("theme", theme)
    except ValueError as e:
        return {"error": str(e)}
    return {"theme": theme}


class MailAlertSettings(BaseModel):
    user: str | None = None
    # Write-only, like the webhook: never returned, "" clears it.
    password: str | None = None


@router.get("/mail-alerts")
def get_mail_alerts():
    """The alert mailbox: whether it is set up and what the last poll did.
    The app password is never returned, only whether one is stored."""
    from dealcourier.realestate import mailalerts

    return mailalerts.status()


@router.put("/mail-alerts", dependencies=[Depends(require_admin)])
def update_mail_alerts(data: MailAlertSettings):
    from dealcourier.config import set_config_value

    if data.user is not None:
        user = data.user.strip()
        if user and "@" not in user:
            return {"error": "That does not look like an email address."}
        set_config_value("mail_alert_user", user)
    if data.password is not None:
        # Google shows app passwords in groups of four; the spaces are not
        # part of the password.
        set_config_value("mail_alert_password", data.password.replace(" ", "").strip())
    return get_mail_alerts()


@router.post("/mail-alerts/test", dependencies=[Depends(require_admin)])
def test_mail_alerts():
    """Log in and count recent alert emails. Imports nothing."""
    from dealcourier.connectors.mailbox import Mailbox

    return Mailbox().test()


@router.post("/mail-alerts/poll", dependencies=[Depends(require_admin)])
def poll_mail_alerts():
    """Import new alert emails now instead of waiting for the next poll."""
    from dealcourier.realestate import mailalerts

    return mailalerts.poll()


class PushSubscription(BaseModel):
    """A browser's PushSubscription, as its toJSON() gives it."""
    endpoint: str
    keys: dict[str, str]


@router.get("/notifications")
def get_notifications(user_id: int = Depends(current_user_id)):
    """Your alert devices, the hunts you follow, the key a browser subscribes
    with, and how many passes of those hunts no alert has reached.

    Endpoints are returned so a page can tell whether it is one of them; they
    are only ever this user's own.
    """
    from dealcourier.notifications import push

    session = get_session()
    try:
        devices = [{"id": d.id, "label": d.label, "endpoint": d.endpoint,
                    "created_at": d.created_at.isoformat()} for d in push.devices_of(session, user_id)]
        followed = [h for h in push.alerting(session, user_id) if users.own_hunt(session, user_id, h)]
        pending = 0
        for hunt_id in followed:
            t = hunts.table(session.connection(), hunt_id)
            pending += session.scalar(select(func.count()).select_from(t).where(
                t.c.state == "passed", t.c.notified_at.is_(None))) if t is not None else 0
    finally:
        session.close()
    return {"public_key": push.public_key(), "devices": devices, "hunts": followed,
            "passed_not_yet_notified": pending}


class HuntAlertSwitch(BaseModel):
    on: bool


@router.put("/notifications/hunts/{hunt_id}")
def set_hunt_alert(hunt_id: int, data: HuntAlertSwitch, user_id: int = Depends(current_user_id)):
    """Your alerts for one hunt, from its Settings: off until you turn them on."""
    from dealcourier.notifications import push

    session = get_session()
    try:
        if users.own_hunt(session, user_id, hunt_id) is None:
            return {"error": "Not found"}
        push.set_alert(session, user_id, hunt_id, data.on)
        return {"hunt_id": hunt_id, "on": data.on}
    finally:
        session.close()


@router.post("/notifications/devices")
def add_push_device(data: PushSubscription, request: Request, user_id: int = Depends(current_user_id)):
    """Turn alerts on for the browser sending this, or refresh its
    subscription (the app sends it again on every open)."""
    from dealcourier.notifications import push

    if not push.is_push_service(data.endpoint):
        return {"error": "That is not a browser push service."}
    if not (data.keys.get("p256dh") and data.keys.get("auth")):
        return {"error": "The subscription has no keys."}
    device_id = push.register(user_id, data.endpoint, data.keys["p256dh"], data.keys["auth"],
                              push.device_label(request.headers.get("user-agent", "")))
    return {"id": device_id}


@router.delete("/notifications/devices/{device_id}")
def remove_push_device(device_id: int, user_id: int = Depends(current_user_id)):
    session = get_session()
    try:
        device = session.get(PushDevice, device_id)
        if device is None or device.user_id != user_id:
            return {"error": "Not found"}
        session.delete(device)
        session.commit()
        return {"deleted": device_id}
    finally:
        session.close()


@router.post("/notifications/test")
def test_notification(user_id: int = Depends(current_user_id)):
    """A test alert to every device of the one asking."""
    from dealcourier.notifications import push

    ok, message = push.send_test(user_id)
    return {"ok": ok, "message": message}


# The config keys the Settings tab may edit, grouped as they're displayed.
#
# An allow-list, not "everything on the dataclass": `host`, `port` and
# `database_path` decide where the process binds and which file it opened, so
# editing them from a page served by that process can only produce a confusing
# half-applied state. They stay in config.yaml.
#
# `hint` is the one-line explanation shown under the field. `restart` marks
# settings that are read once at startup, so the UI can say so rather than
# leaving you wondering why nothing changed.
CONFIG_GROUPS = [
    {
        "title": "Sign-in",
        "fields": [
            {"key": "allowed_emails", "label": "Who may sign in", "type": "text",
             "hint": "Not checked while sign-in is open (users.OPEN_SIGN_IN): any Google account with a "
                     "verified address gets in, with full access.", "restart": True},
        ],
    },
    {
        "title": "AI models",
        "blurb": "All calls go to one OpenAI-compatible backend. Each model "
                 "falls back to the previous when left empty.",
        "fields": [
            {"key": "base_url", "label": "Base URL", "type": "text",
             "hint": "e.g. https://openrouter.ai/api/v1"},
            {"key": "api_key", "label": "API key", "type": "secret",
             "hint": "Shared by everyone's hunts. Write-only: never shown again."},
            {"key": "default_model", "label": "Evaluation model", "type": "text",
             "hint": "High-volume listing evaluation. This is where the spend goes."},
            {"key": "terms_model", "label": "Search-term model", "type": "text",
             "hint": "Low-frequency term generation. Empty reuses the evaluation model."},
            {"key": "search_item_model", "label": "Hunt drafting model", "type": "text",
             "hint": "Runs once per new hunt and writes a whole knowledge base — "
                     "worth your strongest model. Empty falls back to the term model."},
            {"key": "vision_model", "label": "Photo model", "type": "text",
             "hint": "Answers photo markers; must be vision-capable. No fallback: "
                     "empty turns photo analysis off for hunts without their own."},
            {"key": "ai_max_tokens", "label": "Max tokens", "type": "int"},
            {"key": "ai_request_timeout_seconds", "label": "Request timeout (s)",
             "type": "int"},
        ],
    },
    {
        "title": "Evaluation",
        "blurb": "How listings are judged once they've been scraped.",
        "fields": [
            {"key": "eval_workers", "label": "Parallel evaluations", "type": "int",
             "hint": "Threads evaluating while scraping continues. Each one is a "
                     "concurrent AI request — raise only if your rate limit allows.",
             "restart": True},
            {"key": "image_analysis_max_images", "label": "Photos per listing", "type": "int",
             "hint": "Sent to the photo model in one call. More photos cost more tokens."},
        ],
    },
    {
        "title": "Location",
        "fields": [
            {"key": "home_postcode", "label": "Home postcode", "type": "text",
             "hint": "Your own: distances are measured from here. A postcode or an address."},
            {"key": "geo_lookups_enabled", "label": "Location report", "type": "bool",
             "hint": "Noise, transit class, travel times and building data from the "
                     "geo services covering a listing's country."},
        ],
    },
    {
        "title": "Scraping",
        "blurb": "Each source paces itself; the Engine screen shows how.",
        "fields": [
            {"key": "request_timeout_seconds", "label": "HTTP timeout (s)", "type": "int"},
            {"key": "ricardo_auction_max_hours",
             "label": "Skip auctions ending later than (h)", "type": "float",
             "hint": "A lot closing in three weeks is not actionable now, and its "
                     "price is a current bid that will have moved by then. "
                     "0 keeps auctions however far out they end. Applies to eBay too."},
            {"key": "ebay_client_id", "label": "eBay App ID", "type": "text",
             "hint": "eBay is read through its official API: create a Production keyset "
                     "at developer.ebay.com. Empty turns eBay off."},
            {"key": "ebay_client_secret", "label": "eBay Cert ID", "type": "secret"},
            {"key": "ebay_marketplace", "label": "eBay site", "type": "text",
             "hint": "EBAY_CH, EBAY_DE, … Prices are shown in its currency; only items "
                     "shipping to its country are kept."},
        ],
    },
    {
        "title": "Logging",
        "fields": [
            {"key": "log_level", "label": "Log level", "type": "text",
             "hint": "DEBUG, INFO, WARNING or ERROR.", "restart": True},
        ],
    },
]

EDITABLE_KEYS = {f["key"] for g in CONFIG_GROUPS for f in g["fields"]}


# Per user, stored as the user's Home place rather than in config.yaml.
PERSONAL_KEYS = {"home_postcode"}


def _home_postcode(user_id: int) -> str | None:
    home = users.home_place(user_id)
    place = geo.nearest_postcode(home.lat, home.lon, home.country) if home else None
    return place[0] if place else None


@router.get("/settings/schema")
def settings_schema(user_id: int = Depends(current_user_id)):
    """The editable config, with its current values.

    Field definitions travel with the values so the Settings tab renders itself
    from one response — adding a knob means touching CONFIG_GROUPS only, not
    the config, the API and the HTML separately.
    """
    from dealcourier.config import get_config

    cfg = get_config()
    groups = []
    for group in CONFIG_GROUPS:
        fields = []
        for field in group["fields"]:
            value = (_home_postcode(user_id) if field["key"] == "home_postcode"
                     else getattr(cfg, field["key"], None))
            if field["type"] == "secret":   # whether one is set, never the value
                value = bool(value)
            fields.append({**field, "value": value})
        groups.append({**group, "fields": fields})
    return {"groups": groups}


class ConfigUpdate(BaseModel):
    values: dict


@router.put("/settings/config")
def update_config(data: ConfigUpdate, user_id: int = Depends(current_user_id)):
    """Write edited settings back to config.yaml (the admin's to change), or
    to the user's own places for the personal ones.

    Only keys on the allow-list are accepted; anything else is rejected rather
    than ignored, so a typo surfaces instead of silently doing nothing.
    """
    from dealcourier.config import set_config_value

    unknown = [k for k in data.values if k not in EDITABLE_KEYS]
    if unknown:
        return {"error": f"Not editable: {', '.join(sorted(unknown))}"}
    if set(data.values) - PERSONAL_KEYS:
        require_admin(user_id)

    updated, failed = [], []
    for key, value in data.values.items():
        try:
            if key == "home_postcode":
                current = users.home_place(user_id)
                found = geo.resolve(str(value), current.country if current else None)
                if found is None:
                    raise ValueError(f"{value!r} is not a known postcode or address")
                session = get_session()
                try:
                    users.set_home(session, user_id, found["lat"], found["lon"], found["country"])
                    session.commit()
                finally:
                    session.close()
            else:
                set_config_value(key, value)
            updated.append(key)
        except (ValueError, TypeError, OSError) as e:
            failed.append(f"{key}: {e}")

    if failed:
        return {"error": "; ".join(failed), "updated": updated}
    logger.info(f"Settings updated: {', '.join(updated) or 'nothing'}")
    return {"updated": updated}


@router.get("/shops")
def get_enabled_shops():
    """Global shop enable/disable state."""
    enabled = app_settings.get_enabled_shops()
    return {p: (p in enabled) for p in app_settings.ALL_PLATFORMS}


@router.put("/shops", dependencies=[Depends(require_admin)])
def update_enabled_shops(data: dict[str, bool]):
    # A platform left out stays on, as the field defaults used to keep it.
    enabled = app_settings.set_enabled_shops(
        [p for p in app_settings.ALL_PLATFORMS if data.get(p, True)]
    )
    return {p: (p in enabled) for p in app_settings.ALL_PLATFORMS}


@router.post("/eval-all", dependencies=[Depends(require_admin)])
def eval_all_unevaluated():
    """Queue every unjudged listing for the pipeline workers (passes alert
    as they are judged)."""
    from dealcourier import pipeline

    session = get_session()
    try:
        ids = []
        for hunt_id in session.scalars(select(SearchItem.id)):
            t = hunts.table(session.connection(), hunt_id)
            ids += [(hunt_id, i) for i in session.scalars(
                select(t.c.listing_id).where(t.c.state == "new"))] if t is not None else []
    finally:
        session.close()

    if not ids:
        return {"status": "nothing_to_do", "count": 0}

    # The same worker pool the connectors feed, so a bulk run takes turns
    # with new listings instead of running unbounded alongside them.
    pipeline.submit(ids)
    logger.info(f"Eval-all queued {len(ids)} listings")
    return {"status": "started", "count": len(ids)}


# ─── Places ────────────────────────────────────────────────────────

class PlaceCreate(BaseModel):
    label: str
    query: str   # a postcode or an address


def _places_in_use(session, user_id: int) -> set[int]:
    """Places any hunt the user can see measures trips to: with hunts shared,
    a place deleted under someone else's hunt would break its commutes."""
    hunts_of = session.scalars(select(SearchItem).where(SearchItem.id.in_(users.hunt_ids(user_id))))
    return {a.get("place_id") for h in hunts_of
            for a in ((h.property_criteria or {}).get("anchors") or []) if isinstance(a, dict)}


@router.get("/places")
def list_places(user_id: int = Depends(current_user_id)):
    """Home and the places the user's hunts measure trips to."""
    session = get_session()
    try:
        used = _places_in_use(session, user_id)
        return [{"id": p.id, "label": p.label, "lat": p.lat, "lon": p.lon, "country": p.country,
                 "used": p.id in used}
                for p in session.scalars(select(Place).where(Place.user_id == user_id).order_by(Place.id))]
    finally:
        session.close()


@router.post("/places")
def add_place(data: PlaceCreate, user_id: int = Depends(current_user_id)):
    home = users.home_place(user_id)
    found = geo.resolve(data.query, home.country if home else None)
    if found is None or not data.label.strip():
        return {"error": f"{data.query!r} is not a known postcode or address"}
    session = get_session()
    try:
        place = Place(user_id=user_id, label=data.label.strip(), lat=found["lat"], lon=found["lon"],
                      country=found["country"])
        session.add(place)
        session.commit()
        return {"id": place.id}
    finally:
        session.close()


@router.delete("/places/{place_id}")
def delete_place(place_id: int, user_id: int = Depends(current_user_id)):
    """Only a place no hunt uses: a hunt's trips would lose their end."""
    session = get_session()
    try:
        place = session.get(Place, place_id)
        if place is None or place.user_id != user_id:
            return {"error": "Not found"}
        if place.label == users.HOME or place_id in _places_in_use(session, user_id):
            return {"error": "In use"}
        session.delete(place)
        session.commit()
        return {"deleted": place_id}
    finally:
        session.close()
