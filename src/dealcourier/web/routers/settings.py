"""Runtime settings API: config snapshot, theme, shop toggles, bulk eval."""

import logging
import threading

from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import func, select

from dealcourier import settings as app_settings
from dealcourier.db.engine import get_session
from dealcourier.db.models import Listing
from dealcourier.notifications.discord import send_notifications_for_passed

logger = logging.getLogger("dealcourier.web.settings")

router = APIRouter(tags=["settings"])


@router.get("/config")
def get_runtime_config():
    from dealcourier.config import get_config
    from dataclasses import asdict

    cfg = get_config()
    data = asdict(cfg)
    # Redact secrets
    data["api_key"] = "****" if cfg.api_key else "(not set)"
    data["discord_webhook_url"] = "****" if cfg.discord_webhook_url else "(not set)"
    return data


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


class DealFilters(BaseModel):
    # Free-form on purpose: the shape belongs to the Deals screen, and pinning
    # it here would mean a Python change for every filter added to the UI.
    filters: dict


@router.get("/deal-filters")
def get_deal_filters():
    """The saved Deals filter state, or null when the user never changed one."""
    return {"filters": app_settings.get_deal_filters()}


@router.put("/deal-filters")
def update_deal_filters(data: DealFilters):
    try:
        app_settings.set_deal_filters(data.filters)
    except Exception as e:
        return {"error": str(e)}
    return {"filters": data.filters}


@router.get("/home-filters")
def get_home_filters():
    return {"filters": app_settings.get_home_filters()}


@router.put("/home-filters")
def update_home_filters(data: DealFilters):
    try:
        app_settings.set_home_filters(data.filters)
    except Exception as e:
        return {"error": str(e)}
    return {"filters": data.filters}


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


@router.put("/mail-alerts")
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


@router.post("/mail-alerts/test")
def test_mail_alerts():
    """Log in and count recent alert emails. Imports nothing."""
    from dealcourier.realestate import mailalerts

    return mailalerts.test_connection()


@router.post("/mail-alerts/poll")
def poll_mail_alerts():
    """Import new alert emails now instead of waiting for the next poll."""
    from dealcourier.realestate import mailalerts

    return mailalerts.poll()


class NotificationSettings(BaseModel):
    enabled: bool | None = None
    # Write-only. Never returned by GET; sending "" clears it.
    webhook_url: str | None = None


@router.get("/notifications")
def get_notification_settings():
    """Current notification config.

    The webhook URL is deliberately NOT returned -- only whether one is set.
    It's a bearer credential: anyone holding it can post to the channel, and
    the dashboard may be exposed on the LAN.
    """
    from dealcourier.config import get_config

    cfg = get_config()
    session = get_session()
    try:
        pending = session.execute(
            select(func.count(Listing.id)).where(
                Listing.passed_filters == True, Listing.notified == False
            )
        ).scalar() or 0
    finally:
        session.close()

    return {
        "enabled": bool(cfg.discord_enabled),
        "webhook_configured": bool(cfg.discord_webhook_url),
        "passed_not_yet_notified": pending,
    }


@router.put("/notifications")
def update_notification_settings(data: NotificationSettings):
    """Persist notification settings to config.yaml."""
    from dealcourier.config import set_config_value

    fields = {
        "discord_enabled": data.enabled,
        "discord_webhook_url": data.webhook_url,
    }
    updated = []
    for key, value in fields.items():
        if value is None:
            continue  # not supplied -- leave as-is
        if key == "discord_webhook_url":
            value = value.strip()
            if value and not value.startswith("https://"):
                return {"error": "Webhook URL must start with https://"}
        try:
            set_config_value(key, value)
        except ValueError as e:
            return {"error": str(e)}
        updated.append(key)

    logger.info(f"Notification settings updated: {', '.join(updated) or 'nothing'}")
    return get_notification_settings()


@router.post("/notifications/test")
def test_notification():
    """Send a test message to the configured webhook."""
    from dealcourier.notifications.discord import send_test_notification

    ok, message = send_test_notification()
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
        "title": "AI models",
        "blurb": "All calls go to one OpenAI-compatible backend. Each model "
                 "falls back to the previous when left empty.",
        "fields": [
            {"key": "base_url", "label": "Base URL", "type": "text",
             "hint": "e.g. https://openrouter.ai/api/v1"},
            {"key": "default_model", "label": "Evaluation model", "type": "text",
             "hint": "High-volume listing evaluation. This is where the spend goes."},
            {"key": "terms_model", "label": "Search-term model", "type": "text",
             "hint": "Low-frequency term generation. Empty reuses the evaluation model."},
            {"key": "search_item_model", "label": "Search-item generator", "type": "text",
             "hint": "Runs once per new hunt and writes a whole knowledge base — "
                     "worth your strongest model. Empty falls back to the term model."},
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
        ],
    },
    {
        "title": "Location",
        "fields": [
            {"key": "home_postcode", "label": "Home postcode", "type": "text",
             "hint": "Distances are measured from here. Any Swiss 4-digit PLZ."},
        ],
    },
    {
        "title": "Scraping",
        "blurb": "Term sampling and how long each marketplace may spend per hunt.",
        "fields": [
            {"key": "parallel_platforms", "label": "Scrape marketplaces in parallel",
             "type": "bool",
             "hint": "A cycle then takes as long as the slowest marketplace "
                     "rather than the sum of all of them."},
            {"key": "platform_time_budget_minutes",
             "label": "Time budget per marketplace (min)", "type": "float",
             "hint": "Decides how many search terms get sampled from the pool. "
                     "0 queries the whole pool."},
            {"key": "request_timeout_seconds", "label": "HTTP timeout (s)", "type": "int"},
        ],
    },
    {
        "title": "Marketplace tuning",
        "blurb": "Delays are anti-ban measures — ricardo in particular needs a long one. How many terms each marketplace gets is decided by the time budget above, not by a cap.",
        "fields": [
            {"key": "tutti_delay_seconds", "label": "tutti delay (s)", "type": "float"},
            {"key": "ricardo_delay_seconds", "label": "ricardo delay (s)", "type": "float"},
            {"key": "anibis_delay_seconds", "label": "anibis delay (s)", "type": "float"},
            {"key": "ricardo_auction_max_hours",
             "label": "Skip auctions ending later than (h)", "type": "float",
             "hint": "A lot closing in three weeks is not actionable now, and its "
                     "price is a current bid that will have moved by then. "
                     "0 keeps auctions however far out they end."},
        ],
    },
    {
        "title": "Real estate",
        "blurb": "Property hunts: sources, the location report and photo analysis.",
        "fields": [
            {"key": "vision_model", "label": "Photo analysis model", "type": "text",
             "hint": "A vision-capable model on the same backend, e.g. "
                     "google/gemini-2.5-flash. Empty turns photo analysis off."},
            {"key": "image_analysis_max_images", "label": "Photos per listing",
             "type": "int",
             "hint": "Sent in one call. More photos cost more tokens per listing."},
            {"key": "geo_lookups_enabled", "label": "Location report", "type": "bool",
             "hint": "Noise, transit class, commutes and building data from free "
                     "federal and OpenStreetMap services."},
            {"key": "flatfox_delay_seconds", "label": "flatfox delay (s)", "type": "float"},
            {"key": "realadvisor_delay_seconds", "label": "RealAdvisor delay (s)",
             "type": "float"},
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


@router.get("/settings/schema")
def settings_schema():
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
            fields.append({**field, "value": getattr(cfg, field["key"], None)})
        groups.append({**group, "fields": fields})
    return {"groups": groups}


class ConfigUpdate(BaseModel):
    values: dict


@router.put("/settings/config")
def update_config(data: ConfigUpdate):
    """Write edited settings back to config.yaml.

    Only keys on the allow-list are accepted; anything else is rejected rather
    than ignored, so a typo surfaces instead of silently doing nothing.
    """
    from dealcourier.config import set_config_value

    unknown = [k for k in data.values if k not in EDITABLE_KEYS]
    if unknown:
        return {"error": f"Not editable: {', '.join(sorted(unknown))}"}

    updated, failed = [], []
    for key, value in data.values.items():
        try:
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


class ShopSettings(BaseModel):
    tutti: bool = True
    ricardo: bool = True
    anibis: bool = True
    flatfox: bool = True
    realadvisor: bool = True
    comparis: bool = True
    homegate: bool = True
    immoscout24: bool = True


@router.put("/shops")
def update_enabled_shops(data: ShopSettings):
    enabled = app_settings.set_enabled_shops(
        [p for p in app_settings.ALL_PLATFORMS if getattr(data, p)]
    )
    return {p: (p in enabled) for p in app_settings.ALL_PLATFORMS}


@router.post("/eval-all")
def eval_all_unevaluated():
    """Queue every unevaluated listing for the background workers."""
    from dealcourier.scheduler import eval_queue

    session = get_session()
    try:
        ids = list(
            session.execute(
                select(Listing.id).where(Listing.evaluated == False)
            ).scalars().all()
        )
    finally:
        session.close()

    if not ids:
        return {"status": "nothing_to_do", "count": 0}

    # Hand off to the same worker pool the scraper uses instead of spawning a
    # one-off thread, so a bulk re-eval can't run unbounded alongside a cycle.
    eval_queue.submit(ids)

    def _notify_when_done():
        eval_queue.wait_idle()
        sent = send_notifications_for_passed(ids)
        logger.info(f"Eval-all complete: {len(ids)} queued, {sent} notified")

    threading.Thread(target=_notify_when_done, name="eval-all", daemon=True).start()
    logger.info(f"Eval-all queued {len(ids)} listings")
    return {"status": "started", "count": len(ids)}
