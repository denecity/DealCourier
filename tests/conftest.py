"""Shared fixtures. Every test runs against a throwaway SQLite file."""


import pytest

from dealcourier.config import load_config
from dealcourier.db.engine import get_session, init_db
from dealcourier.db.models import SearchItem
from dealcourier.timeutil import utc_now


@pytest.fixture(autouse=True)
def _never_touch_real_files(tmp_path, monkeypatch):
    """Guard: no test may read or write the real config.yaml or database.

    This is autouse and unconditional because the alternative already went
    wrong once -- config-writer tests that didn't request the `db` fixture
    resolved the default relative path and overwrote the developer's real
    config.yaml. Pointing DEALCOURIER_CONFIG at a temp file and chdir'ing out
    of the project directory closes both routes.
    """
    monkeypatch.setenv("DEALCOURIER_CONFIG", str(tmp_path / "isolated-config.yaml"))
    monkeypatch.chdir(tmp_path)
    # Reset the module globals so one test's config can't leak into the next.
    import dealcourier.config as config_module
    monkeypatch.setattr(config_module, "_config", None, raising=False)
    monkeypatch.setattr(config_module, "_config_path", None, raising=False)
    # Same for the database: a test without the `db` fixture must not read
    # the previous test's (users, places, hunts).
    import dealcourier.db.engine as engine_module
    monkeypatch.setattr(engine_module, "_engine", None, raising=False)
    monkeypatch.setattr(engine_module, "_SessionLocal", None, raising=False)
    yield


def admin_id() -> int:
    """The admin's user id: who an anonymous localhost request acts as, and
    who owns hunts created without an owner."""
    from dealcourier import users

    session = get_session()
    try:
        return users.admin_id(session)
    finally:
        session.close()


def as_admin(app):
    """Let a bare test app (routers without the sign-in gate) act as the admin."""
    from dealcourier.web.auth import current_user_id

    admin = admin_id()
    app.dependency_overrides[current_user_id] = lambda: admin
    return app


@pytest.fixture()
def db(tmp_path, monkeypatch):
    """A fresh initialised database, isolated per test."""
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text('api_key: "test"\nlog_level: "DEBUG"\n', encoding="utf-8")
    monkeypatch.setenv("DEALCOURIER_CONFIG", str(cfg_path))
    load_config(str(cfg_path))
    init_db(str(tmp_path / "test.db"))
    # The admin lives at Zurich HB: hunts measure distances from there.
    from dealcourier import users

    session = get_session()
    users.set_home(session, users.admin_id(session), 47.3779, 8.5403, "CH")
    session.commit()
    session.close()
    yield


@pytest.fixture()
def per_user(monkeypatch):
    """Hunts scoped to their owner (users.SHARED off), as before shared access."""
    from dealcourier import users

    monkeypatch.setattr(users, "SHARED", False)


@pytest.fixture()
def allowlist_only(monkeypatch):
    """Sign-in limited to `allowed_emails` (users.OPEN_SIGN_IN off)."""
    from dealcourier import users

    monkeypatch.setattr(users, "OPEN_SIGN_IN", False)


@pytest.fixture()
def search_item(db):
    """An enabled search item with default filters."""
    session = get_session()
    try:
        item = SearchItem(
            name="Test Hunt",
            enabled=True,
            platforms=["tutti", "ricardo"],
            created_at=utc_now(),
            updated_at=utc_now(),
        )
        session.add(item)
        session.commit()
        return item.id
    finally:
        session.close()


def fake_listing(platform, platform_id, title, price, url, postcode=None, **_):
    """A goods sighting as a marketplace would report it."""
    from dealcourier.connectors import Sighting

    return Sighting(source=platform, source_id=platform_id, url=url, title=title,
                    price=price, currency="CHF", country="CH", postcode=postcode)


def fake_connectors(search_fn, names=("tutti", "ricardo")):
    """Stand-in text connectors to drop into runner.CONNECTORS.

    `search_fn(self, term)` returns the sightings for a term; `self.platform`
    is the connector's name. Replacing the registry is the only reliable seam:
    patching a real connector's method would still leave its HTTP client live.
    """
    from dealcourier.connectors import Connector

    return {
        name: type(f"Fake{name.title()}", (Connector,), {
            "name": name, "platform": name, "query_types": {"text"},
            "_fetch": lambda self, query: search_fn(self, query.value["term"]),
        })
        for name in names
    }


# ─── Listings in v1 terms ─────────────────────────────────────────────
# Many tests were written against the v1 `Listing` row. They give their
# listings in those fields, translated here into a shared listing plus a hunt
# row; what they get back is the v3 `db.hunts.Item`.

V1_DEFAULTS = dict(
    id=None, search_item_id=None, platform="tutti", platform_id="1", title="Listing", description=None, category=None,
    price=0, currency="CHF", url="https://example.com/1", image_url=None, seller_name=None,
    postcode=None, location=None, listed_at=None, auction_end_at=None, has_buy_now=True,
    scraped_at=None, evaluated=False, passed_filters=None, shortlisted=False, notified=False,
    latitude=None, longitude=None, geo_precision=None, rooms=None, living_area_m2=None,
    image_urls=None, property_details=None, image_hash=None, duplicate_of_id=None,
)
# v1 listing fields that are attributes now
_ATTRIBUTES = {"category": "category", "seller_name": "seller", "has_buy_now": "has_buy_now",
               "rooms": "rooms", "living_area_m2": "living_area_m2", "image_hash": "image_hash",
               "image_url": "thumbnail"}


def split_v1(row: dict) -> tuple[dict, dict]:
    """A listing in v1 fields as (shared listing columns, hunt row columns)."""
    from datetime import datetime

    details = dict(row.get("property_details") or {})
    attributes = {**details, **{a: row[k] for k, a in _ATTRIBUTES.items() if row.get(k) is not None}}
    for key in ("listed_at", "auction_end_at"):
        if row.get(key) is not None:
            attributes[key] = row[key].isoformat() if isinstance(row[key], datetime) else row[key]
    seen = row.get("scraped_at") or utc_now()
    listing = {
        "id": row.get("id"), "source": row["platform"], "source_id": row["platform_id"],
        "url": row.get("url") or "", "first_seen": seen, "last_seen": seen, "status": "active",
        "title": row.get("title") or "", "text": row.get("description") or "",
        "price": row.get("price"), "currency": row.get("currency") or "CHF",
        "price_period": "month" if details.get("offer_type") == "rent" else "once",
        "country": "CH", "lat": row.get("latitude"), "lon": row.get("longitude"),
        "geo_precision": row.get("geo_precision"), "postcode": row.get("postcode"),
        "place": row.get("location"), "address": attributes.pop("address", None) or None,
        "images": row.get("image_urls") or ([row["image_url"]] if row.get("image_url") else []),
        "attributes": attributes, "entity_id": row.get("duplicate_of_id"),
    }
    if not row.get("evaluated"):
        state = "new"
    elif (row.get("eval_reasoning") or "").startswith("Prefiltered"):
        state = "rejected"
    else:
        state = "passed" if row.get("passed_filters") else "failed"
    hunt = {k: v for k, v in row.items() if k not in V1_DEFAULTS and k != "price_history"}
    hunt.update(state=state, matched_at=seen,
                shortlisted_at=row.get("shortlisted_at") or (seen if row.get("shortlisted") else None),
                notified_at=row.get("notified_at") or (seen if row.get("notified") else None))
    return listing, hunt


def v1_listing(**kw):
    """An unsaved listing given in v1 fields, as the `Item` the pipeline sees
    (any column can be set: there is no table behind it)."""
    from dealcourier.db.hunts import Item

    class Detached(Item):
        price_history = kw.get("price_history", [])

        def __setattr__(self, key, value):
            self._row[key] = value

    listing, row = split_v1({**V1_DEFAULTS, **kw})
    return Detached(None, kw.get("search_item_id"), listing, row)


_ids = iter(range(1, 10**6))


def add_columns(session, hunt_id, values: dict) -> None:
    """Give the hunt's table the columns these values need (a component would
    have added them), typed by the values."""
    from dealcourier.db import hunts

    conn = session.connection()
    for column, value in values.items():
        if value is not None and column not in hunts.table(conn, hunt_id).c:
            kind = ("bool" if isinstance(value, bool) else "int" if isinstance(value, int) else
                    "float" if isinstance(value, float) else "str" if isinstance(value, str) else "json")
            hunts.add_column(conn, hunt_id, column, kind)


def add_listing(session, hunt_id, **kw) -> int:
    """Store a listing given in v1 fields in `hunt_id`; returns its id.
    Hunt columns the table lacks yet are added, typed by their value."""
    from dealcourier.db import hunts
    from dealcourier.db.models import Listing

    n = next(_ids)
    fields = {**V1_DEFAULTS, "platform_id": f"t{n}", "url": f"https://example.com/{n}",
              "scraped_at": utc_now(), **kw}
    if fields["passed_filters"] is not None:   # a verdict implies a judgement
        fields["evaluated"] = True
    listing, row = split_v1(fields)
    obj = Listing(**{k: v for k, v in listing.items() if v is not None or k == "id"})
    session.add(obj)
    session.flush()
    if hunt_id is not None:
        add_columns(session, hunt_id, row)
        session.execute(hunts.table(session.connection(), hunt_id).insert(),
                        [{"listing_id": obj.id, **row}])
    session.commit()
    return obj.id


def load_item(hunt_id, listing_id):
    """The listing as `hunt_id` has it (db/hunts.Item), freshly read."""
    from dealcourier.db import hunts

    return hunts.load(get_session(), hunt_id, listing_id)


def hunt_items(hunt_id) -> list:
    """Everything a hunt has, as `db.hunts.Item`s."""
    from sqlalchemy import select

    from dealcourier.db import hunts

    session = get_session()
    t = hunts.table(session.connection(), hunt_id)
    return [hunts.load(session, hunt_id, i) for i in session.scalars(
        select(t.c.listing_id).order_by(t.c.listing_id))]


def judge(hunt_id, listing_id, passed: bool, **values) -> None:
    """Stand-in for an evaluator: record a verdict the way the real ones do."""
    from dealcourier.db import hunts

    session = get_session()
    try:
        add_columns(session, hunt_id, values)
        item = hunts.load(session, hunt_id, listing_id)
        item.state = "passed" if passed else "failed"
        for key, value in values.items():
            setattr(item, key, value)
        item.commit()
    finally:
        session.close()


def fake_model(monkeypatch, extract=None, judge=None, photos=None) -> list:
    """Stand-in for the model behind pipeline/ai: answers each call with the
    reply given for its prompt, or fails the test if none was given. Returns
    the (prompt, user text) of every call."""
    from dealcourier.pipeline import ai

    calls = []

    def answer(prompt, reply, user):
        calls.append((prompt, user))
        if reply is None:
            raise AssertionError(f"the model must not be asked to {prompt}")
        return reply

    monkeypatch.setattr(ai, "single_message", lambda system, user_content, **kw: answer(
        *(("extract", extract) if '"is_relevant"' in user_content else ("judge", judge)), user_content))
    monkeypatch.setattr(ai, "vision_message", lambda system, user, images, model: answer(
        "photos", photos, user))
    return calls
