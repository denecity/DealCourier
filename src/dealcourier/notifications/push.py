"""Web push alerts: the phones (and browsers) people turned alerts on for.

Each device that said yes is a `PushDevice`: an endpoint at its browser's push
service (Apple, Google, Mozilla, Microsoft) and the keys to encrypt for it.
Which hunts alert whom is a `HuntAlert`, switched on per person in the hunt's
Settings: hunts are shared, so a friend's lamp hunt only buzzes your phone if
you asked it to. A listing's alert goes to every device of everyone who did.
The page side is static/js/alerts.js and /sw.js.

Every push is signed with this server's VAPID key, minted on first use and kept
in config.yaml. A subscription is bound to the key it was made with, so a new
key orphans every device until the app is next opened on it (it re-subscribes
by itself).
"""

import json
import logging
import threading
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from py_vapid import Vapid
from py_vapid.utils import b64urlencode
from pywebpush import WebPushException, webpush
from sqlalchemy import select

from dealcourier import users
from dealcourier.config import get_config, set_config_value
from dealcourier.db.engine import get_session
from dealcourier.db.hunts import Item
from dealcourier.db.models import HuntAlert, PushDevice, User

logger = logging.getLogger("dealcourier.notifications.push")

# A phone that is off or out of signal still gets the alert when it is back,
# for a day; after that the Inbox has it anyway.
TTL = 24 * 3600

# The push service no longer knows the subscription: the browser dropped it,
# and it never comes back.
GONE = (404, 410)

# Where browsers' push services live. The server POSTs to whatever endpoint a
# browser registers, so anything else is refused rather than letting a request
# to /api/notifications/devices aim this machine at an arbitrary URL.
PUSH_HOSTS = ("push.apple.com", "fcm.googleapis.com", "push.services.mozilla.com",
              "notify.windows.com")

_lock = threading.Lock()
_keys: dict[str, Vapid] = {}


# ─── The server's key ──────────────────────────────────────────────

def _mint() -> str:
    """A new P-256 private key as raw base64url, saved to config.yaml.

    Persisted rather than random per start: every subscription is bound to it.
    """
    key = ec.generate_private_key(ec.SECP256R1())
    raw = b64urlencode(key.private_numbers().private_value.to_bytes(32, "big"))
    try:
        set_config_value("vapid_private_key", raw)
        logger.info("Generated a VAPID key for alerts and saved it to config.yaml")
    except Exception as e:  # read-only config, odd permissions, ...
        logger.warning(f"Could not persist vapid_private_key ({e}); devices will "
                       f"have to turn alerts on again after a restart")
    return raw


def vapid() -> Vapid:
    with _lock:
        raw = (get_config().vapid_private_key or "").strip() or _mint()
        if raw not in _keys:
            _keys[raw] = Vapid.from_raw(raw.encode())
        return _keys[raw]


def public_key() -> str:
    """What a browser subscribes with (`applicationServerKey`)."""
    return b64urlencode(vapid().public_key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))


def _contact(session) -> str:
    """Who runs this server, for the push services: the admin's address."""
    return "mailto:" + session.get(User, users.admin_id(session)).email


# ─── Devices ───────────────────────────────────────────────────────

def is_push_service(endpoint: str) -> bool:
    parts = urlsplit(endpoint or "")
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and any(host == h or host.endswith("." + h) for h in PUSH_HOSTS)


def device_label(user_agent: str) -> str:
    """What to call a device in the list: its kind, and its browser where
    that says something (on an iPhone every browser is Safari underneath)."""
    ua = user_agent or ""
    for kind in ("iPhone", "iPad"):
        if kind in ua:
            return kind
    system = next((name for marker, name in (("Android", "Android"), ("Windows", "Windows"),
                                             ("Macintosh", "Mac"), ("Linux", "Linux")) if marker in ua),
                  "Browser")
    browser = next((name for marker, name in (("Edg/", "Edge"), ("Firefox/", "Firefox"),
                                              ("SamsungBrowser", "Samsung Internet"), ("Chrome/", "Chrome"),
                                              ("Safari/", "Safari")) if marker in ua), None)
    return f"{system} · {browser}" if browser else system


def register(user_id: int, endpoint: str, p256dh: str, auth: str, label: str) -> int:
    """Save a device's subscription, or refresh it. Keyed by endpoint: the app
    sends it again on every open, and a browser someone else signed in on
    before now alerts whoever is signed in."""
    session = get_session()
    try:
        device = session.scalar(select(PushDevice).where(PushDevice.endpoint == endpoint))
        if device is None:
            device = PushDevice(endpoint=endpoint)
            session.add(device)
            logger.info(f"Alerts turned on: {label} (user {user_id})")
        device.user_id, device.p256dh, device.auth, device.label = user_id, p256dh, auth, label
        session.commit()
        return device.id
    finally:
        session.close()


def devices_of(session, user_id: int) -> list[PushDevice]:
    return session.scalars(select(PushDevice).where(PushDevice.user_id == user_id)
                           .order_by(PushDevice.id)).all()


# ─── Which hunts ───────────────────────────────────────────────────

def alerting(session, user_id: int) -> list[int]:
    """The hunts whose passes this user turned alerts on for."""
    return session.scalars(select(HuntAlert.hunt_id).where(HuntAlert.user_id == user_id)
                           .order_by(HuntAlert.hunt_id)).all()


def set_alert(session, user_id: int, hunt_id: int, on: bool) -> None:
    """Follow or stop following a hunt. From now on: passes before it are
    not sent."""
    row = session.scalar(select(HuntAlert).where(HuntAlert.user_id == user_id,
                                                 HuntAlert.hunt_id == hunt_id))
    if on and row is None:
        session.add(HuntAlert(user_id=user_id, hunt_id=hunt_id))
    elif not on and row is not None:
        session.delete(row)
    session.commit()


def _recipients(session, hunt_id: int | None) -> list[int]:
    """Who follows the hunt, among those who may still see it (with hunts
    no longer shared, someone else's stops alerting you)."""
    if hunt_id is None:
        return []
    followers = session.scalars(select(HuntAlert.user_id).where(HuntAlert.hunt_id == hunt_id)).all()
    return [u for u in followers if users.own_hunt(session, u, hunt_id) is not None]


# ─── Alerts ────────────────────────────────────────────────────────

def summary_line(listing: Item) -> str:
    """The one line under the title: price, value factor, distance.

    What you need to decide whether to open it; everything else is one tap
    away. Unknown values are omitted rather than printed as "N/A" -- a
    placeholder costs the same space as a real number and carries none.
    """
    if listing.offer_type:
        return _property_line(listing)
    parts = [f"{listing.price} {listing.currency}" if listing.price else "Free"]
    if listing.value_factor:
        parts.append(f"{listing.value_factor:.1f}x value")
    if listing.distance_km is not None:
        parts.append(f"{listing.distance_km:.0f} km")
    return " · ".join(parts)


def _property_line(listing: Item) -> str:
    """Homes: rent, size, the rank, and the one commute that matters most.

    The commute beats the value factor here: whether a flat is worth a call
    is decided first by where it is, and the factor is one tap away.
    """
    unit = f" {listing.currency}" + ("/mo" if listing.price_period == "month" else "")
    parts = [f"{listing.price or 0:,}{unit}".replace(",", "'")]
    if listing.rooms:
        parts.append(f"{listing.rooms:g} rooms")
    if listing.living_area_m2:
        parts.append(f"{listing.living_area_m2:g} m²")
    if listing.rank is not None:
        parts.append(f"rank {listing.rank:.0f}")
    commutes = [c for c in ((listing.geo_report or {}).get("commutes") or [])
                if c.get("minutes") is not None]
    if commutes:
        best = min(commutes, key=lambda c: c["minutes"])
        parts.append(f"{best['label']} {best['minutes']} min")
    if listing.place:
        parts.append(listing.place)
    return " · ".join(parts)


def alert(listing: Item) -> dict:
    """What /sw.js turns into a notification. A tap opens the listing in its
    hunt (seen, one tap from shortlisting); where the browser offers buttons,
    one goes straight to the source."""
    return {
        "title": (listing.title or "")[:120],
        "body": summary_line(listing),
        "url": f"/#/hunt/{listing.hunt_id}/inbox/{listing.id}" if listing.hunt_id else "/",
        "source": listing.source or "",
        "source_url": listing.url,
        "image": listing.thumbnail,
        # The same listing alerted again replaces its notification.
        "tag": f"{listing.hunt_id}-{listing.id}",
    }


def _push(session, devices: list[PushDevice], data: dict) -> int:
    """Send `data` to each device; how many took it. Devices their push
    service no longer knows are deleted."""
    body, contact, sent = json.dumps(data), _contact(session), 0
    for device in devices:
        name = device.label or "a device"
        try:
            webpush({"endpoint": device.endpoint, "keys": {"p256dh": device.p256dh, "auth": device.auth}},
                    body, vapid_private_key=vapid(),
                    # A fresh dict per device: webpush writes the push
                    # service's origin into it as the audience.
                    vapid_claims={"sub": contact}, ttl=TTL, timeout=10,
                    # Wake the phone: reacting first is the point.
                    headers={"Urgency": "high"})
            sent += 1
        except WebPushException as e:
            if e.status_code in GONE:
                session.delete(device)
                logger.info(f"Alerts: {name} unsubscribed, removed")
            else:
                text = (getattr(e.response, "text", "") or "")[:200]
                logger.warning(f"Alert to {name} failed: HTTP {e.status_code} {text}")
        except Exception as e:  # network, a broken stored key: one device must not stop the rest
            logger.warning(f"Alert to {name} failed: {e}")
    session.commit()
    return sent


def send_listing_notification(listing: Item) -> bool:
    """Alert everyone following the hunt, on every device they turned alerts on.

    Every listing that passes its hunt is sent; there are no thresholds here.
    The hunt already decided what counts as a deal, and a second set of gates
    on top only ever produced silence that was hard to explain. If you want
    fewer alerts, tighten the hunt. True once at least one device took it.
    """
    session = get_session()
    try:
        recipients = _recipients(session, listing.hunt_id)
        devices = session.scalars(select(PushDevice).where(PushDevice.user_id.in_(recipients))
                                  .order_by(PushDevice.id)).all() if recipients else []
        if not devices:
            logger.debug(f"Listing {listing.id} not alerted: "
                         + ("nobody follows its hunt" if not recipients else "no follower has a device on"))
            return False
        sent = _push(session, devices, alert(listing))
        if sent:
            logger.info(f"Alert sent for listing {listing.id}: '{listing.title}' "
                        f"({sent} device{'s' if sent > 1 else ''})")
        return sent > 0
    finally:
        session.close()


def send_test(user_id: int) -> tuple[bool, str]:
    """A test alert to every device of this user. Returns (ok, message)."""
    session = get_session()
    try:
        devices = devices_of(session, user_id)
        if not devices:
            return False, "No device has alerts on yet. Turn them on here, on the phone that should get them."
        total = len(devices)
        sent = _push(session, devices, {
            "title": "DealCourier test alert",
            "body": "Real alerts carry the listing's title, then its price, value and distance.",
            "url": "/#/settings", "tag": "test",
        })
    finally:
        session.close()
    if sent == total:
        return True, f"Sent to {total} device{'s' if total > 1 else ''}."
    if sent:
        return True, f"Sent to {sent} of {total} devices; the log says what happened to the rest."
    return False, "No device took it; the log says why."
