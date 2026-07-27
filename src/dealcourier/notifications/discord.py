"""Discord webhook notifications."""

import logging

from discord_webhook import DiscordWebhook, DiscordEmbed
from sqlalchemy import select

from dealcourier.timeutil import utc_now
from dealcourier.config import get_config
from dealcourier.db.engine import get_session
from dealcourier.db.models import Listing, SearchItem

logger = logging.getLogger("dealcourier.notifications.discord")


def webhook_for(listing: Listing, session=None) -> str:
    """The webhook this listing's alert should go to.

    A search item may carry its own URL so one hunt's deals land in their own
    channel; anything without one falls back to the global webhook. Resolved
    per listing rather than per run because a single cycle covers every hunt.
    """
    cfg = get_config()
    if not listing.search_item_id:
        return cfg.discord_webhook_url

    own_session = session is None
    session = session or get_session()
    try:
        item = session.get(SearchItem, listing.search_item_id)
        override = (item.discord_webhook_url or "").strip() if item else ""
        return override or cfg.discord_webhook_url
    finally:
        if own_session:
            session.close()


def notification_blocked_reason(listing: Listing) -> str | None:
    """Why this listing would not be notified, or None if it would be.

    Split out so the Schedule tab can explain a silent webhook instead of
    leaving you guessing which threshold swallowed it.

    Thresholds are strict about unknowns: if you asked for "within 25 km" and
    the distance is unknown, the listing is not known to qualify, so it is
    suppressed rather than pushed. Same for profit when the AI produced no
    estimated value.
    """
    cfg = get_config()
    if not cfg.discord_enabled:
        return "notifications are disabled (discord_enabled)"
    # Checked via the resolver, so a hunt with its own webhook still sends even
    # when no global one is configured.
    if not webhook_for(listing):
        return "no webhook URL configured"

    if cfg.discord_min_value_factor > 0:
        if listing.value_factor is None:
            return "no value factor (not evaluated) and min_value_factor is set"
        if listing.value_factor < cfg.discord_min_value_factor:
            return (
                f"value factor {listing.value_factor} below "
                f"min_value_factor {cfg.discord_min_value_factor}"
            )

    if cfg.discord_min_profit > 0:
        if listing.estimated_value is None:
            return "no estimated value (not evaluated) and min_profit is set"
        profit = listing.estimated_value - listing.price
        if profit < cfg.discord_min_profit:
            return f"profit {profit} CHF below min_profit {cfg.discord_min_profit} CHF"

    if cfg.discord_max_distance_km > 0:
        if listing.distance_km is None:
            return "distance unknown and max_distance_km is set"
        if listing.distance_km > cfg.discord_max_distance_km:
            return (
                f"distance {listing.distance_km} km exceeds "
                f"max_distance_km {cfg.discord_max_distance_km} km"
            )

    return None


def _summary_line(listing: Listing) -> str:
    """The one line under the title: price, value factor, distance.

    A single description line rather than embed fields on purpose. Each field
    costs two lines (label above value), so the previous eight-field layout plus
    the AI's reasoning in the footer filled a phone screen with one alert. What
    is left is what you need to decide whether to open the link; everything else
    is one tap away in the dashboard.

    Unknown values are omitted rather than printed as "N/A" -- a placeholder
    costs the same space as a real number and carries none.
    """
    parts = [f"**{listing.price} CHF**" if listing.price else "**Free**"]
    if listing.value_factor:
        parts.append(f"{listing.value_factor:.1f}x value")
    if listing.distance_km is not None:
        parts.append(f"{listing.distance_km:.0f} km")
    return "  ·  ".join(parts)


def send_listing_notification(listing: Listing) -> bool:
    """Send a Discord notification for a single listing.

    Returns True if the notification was sent successfully.
    """
    reason = notification_blocked_reason(listing)
    if reason is not None:
        logger.debug(f"Listing {listing.id} not notified: {reason}")
        return False

    webhook = DiscordWebhook(url=webhook_for(listing))

    # Color based on value factor
    if listing.value_factor and listing.value_factor >= 2.0:
        color = "2ecc71"  # Green - great deal
    elif listing.value_factor and listing.value_factor >= 1.5:
        color = "f39c12"  # Yellow/orange - good deal
    else:
        color = "3498db"  # Blue - standard

    embed = DiscordEmbed(
        title=listing.title[:256],
        url=listing.url,
        description=_summary_line(listing),
        color=color,
    )

    # Thumbnail, not image: set_image renders full-width and would on its own
    # undo the point of the compact layout on a phone.
    if listing.image_url:
        embed.set_thumbnail(url=listing.image_url)

    webhook.add_embed(embed)

    try:
        response = webhook.execute()
        if response and (response.status_code == 200 or response.status_code == 204):
            logger.info(f"Notification sent for listing {listing.id}: '{listing.title}'")
            return True
        else:
            status = response.status_code if response else "no response"
            logger.warning(f"Discord webhook returned status {status}")
            return False
    except Exception as e:
        logger.error(f"Failed to send Discord notification: {e}")
        return False


def send_notifications_for_passed(listing_ids: list[int]) -> int:
    """Send notifications for all passed, un-notified listings.

    Returns the number of notifications sent.
    """
    session = get_session()
    sent = 0

    try:
        listings = session.execute(
            select(Listing).where(
                Listing.id.in_(listing_ids),
                Listing.passed_filters == True,
                Listing.notified == False,
            )
        ).scalars().all()

        for listing in listings:
            if send_listing_notification(listing):
                listing.notified = True
                listing.notified_at = utc_now()
                sent += 1

        session.commit()
        logger.info(f"Sent {sent}/{len(listings)} notifications")
        return sent

    except Exception as e:
        session.rollback()
        logger.error(f"Notification batch failed: {e}")
        return 0
    finally:
        session.close()


def send_test_notification() -> tuple[bool, str]:
    """Post a test embed to the configured webhook.

    Returns (ok, message). Deliberately bypasses the value/profit/distance
    thresholds -- it verifies the webhook itself, not your filter settings.
    """
    cfg = get_config()
    if not cfg.discord_webhook_url:
        return False, "No webhook URL configured."

    webhook = DiscordWebhook(url=cfg.discord_webhook_url)
    embed = DiscordEmbed(
        title="DealCourier test notification",
        description=(
            "@everyone If you can read this, the webhook works. Real alerts are "
            "one line: the listing title links through, with its price, value "
            "factor and distance below and a thumbnail alongside."
        ),
        color="5865f2",
    )
    embed.add_embed_field(name="Notifications", inline=True,
                          value="enabled" if cfg.discord_enabled else "**disabled**")
    embed.add_embed_field(name="Min value factor", inline=True,
                          value=str(cfg.discord_min_value_factor or "off"))
    embed.add_embed_field(name="Min profit", inline=True,
                          value=f"{cfg.discord_min_profit} CHF" if cfg.discord_min_profit else "off")
    embed.add_embed_field(name="Max distance", inline=True,
                          value=f"{cfg.discord_max_distance_km} km" if cfg.discord_max_distance_km else "off")
    embed.set_footer(text=f"Sent {utc_now():%Y-%m-%d %H:%M} UTC")
    webhook.add_embed(embed)

    try:
        response = webhook.execute()
    except Exception as e:
        logger.error(f"Test notification failed: {e}")
        return False, f"Request failed: {e}"

    if response is None:
        return False, "No response from Discord."
    if response.status_code in (200, 204):
        logger.info("Test notification sent successfully")
        if not cfg.discord_enabled:
            return True, ("Test message delivered — but notifications are "
                          "disabled, so real deals will not be sent.")
        return True, "Test message delivered."

    body = (response.text or "")[:200]
    logger.warning(f"Test notification rejected: HTTP {response.status_code} {body}")
    if response.status_code == 401:
        return False, "Discord rejected the webhook (401) — the URL is wrong or was revoked."
    if response.status_code == 404:
        return False, "Discord returned 404 — the webhook no longer exists."
    if response.status_code == 429:
        return False, "Rate limited by Discord (429). Wait a moment and retry."
    return False, f"Discord returned HTTP {response.status_code}: {body}"
