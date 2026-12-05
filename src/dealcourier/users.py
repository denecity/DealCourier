"""Users, their places, and what each of them may see.

A handful of people (D1 in docs/v3-roadmap.md), added by hand to
`allowed_emails` and signed in with Google. Every hunt records who made it
(D2). For now ownership is not enforced (`SHARED`): whoever gets through the
sign-in sees and changes every hunt and every global setting. Every scoping
rule lives here so that the API, the MCP tools and the tests all ask the same
question the same way -- and turning `SHARED` off restores per-user hunts.
"""

import hashlib
import logging
import secrets

from sqlalchemy import select

from dealcourier.config import get_config
from dealcourier.db import hunts
from dealcourier.db.engine import get_session
from dealcourier.db.models import Place, SearchItem, User

logger = logging.getLogger("dealcourier.users")

# Owner of a database that has no allowed_emails yet (a fresh local install).
# Renamed to the first allowed address once one is configured, so whatever was
# set up locally moves with it instead of being stranded on a dead account.
PLACEHOLDER_EMAIL = "owner@localhost"

# The place distances are measured from.
HOME = "Home"

# Everyone signed in has full access: all hunts, all settings. Hunts still
# record their owner (whose Home their distances use); nothing checks it.
SHARED = True
# Any Google account with a verified address may sign in; `allowed_emails`
# is not checked. Off: only the addresses listed there.
OPEN_SIGN_IN = True


def may_sign_in(email: str | None) -> bool:
    email = (email or "").strip().lower()
    return bool(email) and (OPEN_SIGN_IN or email in allowed_emails())


def allowed_emails() -> list[str]:
    """`allowed_emails` in order, lowercased. The first one is the admin."""
    seen: list[str] = []
    for e in (get_config().allowed_emails or "").split(","):
        e = e.strip().lower()
        if e and e not in seen:
            seen.append(e)
    return seen


def sync(session) -> None:
    """Make the users table match `allowed_emails`.

    Runs on every start and is idempotent. Users removed from the allowlist are
    kept, not deleted: their hunts stay theirs, and sign-in is refused anyway
    because every request re-checks the allowlist.
    """
    emails = allowed_emails()
    users = {u.email: u for u in session.scalars(select(User))}
    if emails and set(users) == {PLACEHOLDER_EMAIL}:
        users[PLACEHOLDER_EMAIL].email = emails[0]
        users = {emails[0]: users.pop(PLACEHOLDER_EMAIL)}
    for email in emails or ([] if users else [PLACEHOLDER_EMAIL]):
        if email not in users:
            users[email] = User(email=email, is_admin=not users)
            session.add(users[email])
    session.commit()


def admin_id(session) -> int:
    return session.scalar(select(User.id).order_by(User.is_admin.desc(), User.id).limit(1))


def user_id_for_email(session, email: str) -> int | None:
    return session.scalar(select(User.id).where(User.email == (email or "").lower()))


def ensure_user(session, email: str) -> int:
    """The user for a signed-in address, made on first sign-in."""
    email = email.strip().lower()
    user_id = user_id_for_email(session, email)
    if user_id is None:
        session.add(User(email=email, is_admin=False))
        session.commit()
        user_id = user_id_for_email(session, email)
    return user_id


def describe(user_id: int) -> dict | None:
    session = get_session()
    try:
        user = session.get(User, user_id)
        if user is None:
            return None
        return {"id": user.id, "email": user.email, "name": user.name,
                "is_admin": bool(user.is_admin), "has_mcp_token": bool(user.mcp_token_hash)}
    finally:
        session.close()


# ─── Scoping ─────────────────────────────────────────────────────────

def hunt_ids(user_id: int):
    """The hunt ids this user may see, as a subquery for `.in_()`."""
    if SHARED:
        return select(SearchItem.id)
    return select(SearchItem.id).where(SearchItem.owner_id == user_id)


def is_admin(user_id: int) -> bool:
    return SHARED or bool((describe(user_id) or {}).get("is_admin"))


def own_hunt(session, user_id: int, hunt_id: int) -> SearchItem | None:
    """The hunt if this user may use it. Someone else's (when not SHARED) is
    indistinguishable from a missing one, so ids cannot be probed."""
    hunt = session.get(SearchItem, hunt_id)
    return hunt if hunt is not None and (SHARED or hunt.owner_id == user_id) else None


def own_items(session, user_id: int, listing_id: int, hunt_id: int | None = None) -> list:
    """The listing as each of the user's hunts (or just `hunt_id`) has it."""
    if hunt_id is None:
        ids = session.scalars(hunt_ids(user_id)).all()
    else:
        ids = [hunt_id] if own_hunt(session, user_id, hunt_id) else []
    return [i for i in (hunts.load(session, h, listing_id) for h in ids) if i is not None]


# ─── MCP tokens ──────────────────────────────────────────────────────

def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue_mcp_token(user_id: int) -> str:
    """A fresh token for this user, replacing (and so revoking) the old one."""
    token = secrets.token_urlsafe(32)
    session = get_session()
    try:
        session.get(User, user_id).mcp_token_hash = _hash(token)
        session.commit()
    finally:
        session.close()
    return token


def user_id_for_mcp_token(token: str) -> int | None:
    """Only users still on the allowlist: removing someone revokes their token
    too, exactly like their sign-in."""
    if not token or len(token) < 16:
        return None
    session = get_session()
    try:
        user = session.scalar(select(User).where(User.mcp_token_hash == _hash(token)))
        if user is None or (not may_sign_in(user.email) and user.email != PLACEHOLDER_EMAIL):
            return None
        return user.id
    finally:
        session.close()


# ─── Places ──────────────────────────────────────────────────────────

def home_place(user_id: int | None = None, session=None) -> Place | None:
    """The user's Home, else the admin's (the installation's default, so a new
    user gets distances before setting their own), else None."""
    own = session is None
    session = session or get_session()
    try:
        ids = list(dict.fromkeys(i for i in (user_id, admin_id(session)) if i))
        places = {p.user_id: p for p in session.scalars(
            select(Place).where(Place.user_id.in_(ids), Place.label == HOME))}
        place = next((places[i] for i in ids if i in places), None)
        if place is not None and own:
            session.expunge(place)
        return place
    finally:
        if own:
            session.close()


def home(user_id: int | None = None, session=None) -> tuple[float, float] | None:
    place = home_place(user_id, session)
    return (place.lat, place.lon) if place else None


def set_home(session, user_id: int, lat: float, lon: float, country: str | None = None) -> None:
    place = session.scalar(select(Place).where(Place.user_id == user_id, Place.label == HOME))
    if place is None:
        session.add(Place(user_id=user_id, label=HOME, lat=lat, lon=lon, country=country))
    else:
        place.lat, place.lon, place.country = lat, lon, country


def anchor_refs(session, user_id: int, anchors: list) -> list[dict]:
    """Store anchors as references to the owner's places.

    The hunt editor sends label + coordinates; the place is found (or made)
    here, so the same office used by two hunts is one place.
    """
    refs = []
    for a in anchors:
        if not isinstance(a, dict) or a.get("lat") is None or a.get("lon") is None:
            continue
        ref = {"max_minutes": a.get("max_minutes"), "weight": a.get("weight", 1.0)}
        label = str(a.get("label") or "Anchor")
        place = session.scalar(select(Place).where(
            Place.user_id == user_id, Place.label == label,
            Place.lat == float(a["lat"]), Place.lon == float(a["lon"])))
        if place is None:
            place = Place(user_id=user_id, label=label, lat=float(a["lat"]),
                          lon=float(a["lon"]), country=a.get("country"))
            session.add(place)
            session.flush()
        refs.append({**ref, "place_id": place.id})
    return refs


def expand_anchors(anchors: list) -> list:
    """Fill label and coordinates into anchor references, for readers."""
    ids = [a["place_id"] for a in anchors if isinstance(a, dict) and "place_id" in a]
    if not ids:
        return anchors
    session = get_session()
    try:
        places = {p.id: p for p in session.scalars(select(Place).where(Place.id.in_(ids)))}
    finally:
        session.close()
    out = []
    for a in anchors:
        place = places.get(a.get("place_id")) if isinstance(a, dict) else None
        if place is not None:
            a = {**a, "label": place.label, "lat": place.lat, "lon": place.lon}
        out.append(a)
    return out
