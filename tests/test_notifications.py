"""Web push alerts: who gets them, what they say, the devices API, and the
server key."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from conftest import v1_listing

from dealcourier import users
from dealcourier.config import get_config, load_config, set_config_value
from dealcourier.db.engine import get_session
from dealcourier.db.models import PushDevice, SearchItem
from dealcourier.notifications import push
from dealcourier.web.auth import current_user_id

APPLE = "https://web.push.apple.com/QGuQyavXutnMH"
FCM = "https://fcm.googleapis.com/fcm/send/dpH5lCsTSSM"
A, B = "a@example.org", "b@example.org"


def listing(**kw):
    defaults = dict(
        platform="tutti", platform_id="1", title="thing", price=100,
        url="https://x.test/1", estimated_value=300, value_factor=3.0,
        distance_km=10.0,
    )
    return v1_listing(**{**defaults, **kw})


@pytest.fixture()
def people(db):
    """A and B, each with a hunt; A has a phone and a laptop and follows
    their hunt, B has a phone and follows nothing."""
    set_config_value("allowed_emails", f"{A}, {B}")
    session = get_session()
    try:
        users.sync(session)
        a, b = (users.user_id_for_email(session, e) for e in (A, B))
        hunt_a, hunt_b = SearchItem(name="A lamps", owner_id=a), SearchItem(name="B bikes", owner_id=b)
        session.add_all([hunt_a, hunt_b])
        session.commit()
        ids = dict(a=a, b=b, hunt_a=hunt_a.id, hunt_b=hunt_b.id)
        push.set_alert(session, a, hunt_a.id, True)
    finally:
        session.close()
    push.register(a, APPLE + "a", "p", "s", "iPhone")
    push.register(a, FCM + "a", "p", "s", "Windows · Chrome")
    push.register(b, APPLE + "b", "p", "s", "iPhone")
    return ids


@pytest.fixture()
def sent(monkeypatch):
    """Every push that would go out, as (endpoint, payload, claims); an
    endpoint listed in `sent.fail` answers with that HTTP status."""
    import json

    calls = type("Calls", (list,), {})()
    calls.fail = {}

    def fake(info, data, vapid_private_key, vapid_claims, **kw):
        status = calls.fail.get(info["endpoint"])
        if status:
            raise push.WebPushException("no", response=SimpleNamespace(status_code=status, text="gone"))
        calls.append((info["endpoint"], json.loads(data), vapid_claims, kw))

    monkeypatch.setattr(push, "webpush", fake)
    return calls


def endpoints(user_id):
    session = get_session()
    try:
        return sorted(d.endpoint for d in push.devices_of(session, user_id))
    finally:
        session.close()


# ─── Who gets it ──────────────────────────────────────

def follow(user_id, hunt_id, on=True):
    session = get_session()
    try:
        push.set_alert(session, user_id, hunt_id, on)
    finally:
        session.close()


def test_an_alert_goes_to_every_device_of_the_hunts_followers_only(people, sent):
    """Hunts are shared, alerts are not: B's phone stays quiet for A's lamps."""
    assert push.send_listing_notification(listing(search_item_id=people["hunt_a"])) is True
    assert sorted(e for e, *_ in sent) == sorted([APPLE + "a", FCM + "a"])


def test_a_hunt_nobody_follows_is_not_alerted(people, sent):
    """Opt-in, even for the hunt's owner: B has a phone and owns the bikes,
    but never said Alert me. False, so the listing stays un-notified rather
    than marked as told."""
    assert push.send_listing_notification(listing(search_item_id=people["hunt_b"])) is False
    assert sent == []


def test_following_without_a_device_is_not_alerting(people, sent):
    session = get_session()
    session.query(PushDevice).filter(PushDevice.user_id == people["a"]).delete()
    session.commit()
    session.close()
    assert push.send_listing_notification(listing(search_item_id=people["hunt_a"])) is False


def test_anyone_may_follow_a_shared_hunt_and_stop_again(people, sent):
    follow(people["b"], people["hunt_a"])
    push.send_listing_notification(listing(search_item_id=people["hunt_a"]))
    assert sorted(e for e, *_ in sent) == sorted([APPLE + "a", FCM + "a", APPLE + "b"])

    follow(people["a"], people["hunt_a"], on=False)
    sent.clear()
    push.send_listing_notification(listing(search_item_id=people["hunt_a"]))
    assert [e for e, *_ in sent] == [APPLE + "b"]


def test_a_followed_hunt_you_can_no_longer_see_stops_alerting(people, sent, per_user):
    """Hunts scoped to their owner again: B's old follow of A's lamps must not
    keep telling B about a hunt B cannot open."""
    follow(people["b"], people["hunt_a"])
    push.send_listing_notification(listing(search_item_id=people["hunt_a"]))
    assert APPLE + "b" not in [e for e, *_ in sent]


def test_deleting_a_hunt_drops_its_followers(people):
    """Or a new hunt given the same id would alert whoever followed the old one."""
    session = get_session()
    try:
        session.delete(session.get(SearchItem, people["hunt_a"]))
        session.commit()
        assert push.alerting(session, people["a"]) == []
    finally:
        session.close()


def test_a_device_the_push_service_forgot_is_removed(people, sent):
    sent.fail[APPLE + "a"] = 410
    assert push.send_listing_notification(listing(search_item_id=people["hunt_a"])) is True
    assert endpoints(people["a"]) == [FCM + "a"]


def test_other_failures_keep_the_device_and_the_rest_still_get_it(people, sent):
    """A 403 can be our own key's fault; deleting every device over it would
    make one bug cost everyone their alerts."""
    sent.fail[APPLE + "a"] = 403
    assert push.send_listing_notification(listing(search_item_id=people["hunt_a"])) is True
    assert [e for e, *_ in sent] == [FCM + "a"]
    assert endpoints(people["a"]) == sorted([APPLE + "a", FCM + "a"])


def test_each_device_gets_its_own_claims(people, sent):
    """webpush writes the push service's origin into the claims as their
    audience; one shared dict would sign Google's push with Apple's."""
    push.send_listing_notification(listing(search_item_id=people["hunt_a"]))
    (_, _, first, _), (_, _, second, _) = sent
    assert first is not second
    assert first["sub"] == f"mailto:{A}"


def test_alerts_wake_the_phone_and_wait_a_day_for_it(people, sent):
    push.send_listing_notification(listing(search_item_id=people["hunt_a"]))
    kw = sent[0][3]
    assert kw["ttl"] == 24 * 3600 and kw["headers"]["Urgency"] == "high"


# ─── What it says ──────────────────────────────────────

def test_alert_carries_only_what_decides_whether_to_open_it():
    a = push.alert(listing(id=42, search_item_id=7, title="RTX 4060", price=250, value_factor=2.4,
                           distance_km=12.4, image_url="https://img.test/a.jpg",
                           eval_reasoning="A very long explanation " * 50))
    assert a["title"] == "RTX 4060"
    assert a["body"] == "250 CHF · 2.4x value · 12 km"
    assert a["source"] == "tutti" and a["source_url"] == "https://x.test/1"
    assert a["image"] == "https://img.test/a.jpg"
    # A tap opens it in its hunt, where the app marks it seen.
    assert a["url"] == "/#/hunt/7/inbox/42" and a["tag"] == "7-42"
    assert "explanation" not in str(a)


def test_unknown_values_are_omitted_not_printed_as_na():
    """"N/A" costs the same width as a real number and carries none."""
    assert push.summary_line(listing(value_factor=None, distance_km=None, estimated_value=None)) == "100 CHF"
    assert push.summary_line(listing(price=0, value_factor=None, distance_km=None)) == "Free"


def test_a_passing_listing_is_always_alerted(people, sent):
    """No thresholds here. The hunt already decided what counts as a deal; a
    second set of gates on top only produced silence that was hard to explain."""
    for kw in (dict(value_factor=1.01), dict(value_factor=None), dict(distance_km=900.0), dict(price=0)):
        assert push.send_listing_notification(listing(search_item_id=people["hunt_a"], **kw)) is True


def test_the_discord_settings_are_gone(db):
    """A stale config.yaml naming them must not quietly mean anything."""
    cfg = get_config()
    for key in ("discord_enabled", "discord_webhook_url"):
        assert not hasattr(cfg, key), f"{key} still exists"


# ─── Devices ──────────────────────────────────────

@pytest.mark.parametrize("endpoint,ok", [
    (APPLE, True), (FCM, True), ("https://updates.push.services.mozilla.com/wpush/v2/x", True),
    ("https://wns2-db5p.notify.windows.com/w/?token=x", True),
    ("http://fcm.googleapis.com/fcm/send/x", False),
    ("https://fcm.googleapis.com.evil.example/x", False),
    ("https://evilfcm.googleapis.com.example/x", False),
    ("https://127.0.0.1:8000/api/settings", False),
    ("", False),
])
def test_only_browser_push_services_are_accepted(endpoint, ok):
    """The server POSTs to whatever is registered, so a registration must not
    be a way to aim it at an arbitrary URL."""
    assert push.is_push_service(endpoint) is ok


@pytest.mark.parametrize("ua,label", [
    ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Safari/604.1",
     "iPhone"),
    ("Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 Chrome/141.0 Mobile Safari/537.36",
     "Android · Chrome"),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/141.0 Safari/537.36 Edg/141.0",
     "Windows · Edge"),
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:144.0) Gecko/20100101 Firefox/144.0", "Mac · Firefox"),
    ("", "Browser"),
])
def test_devices_are_named_by_what_they_are(ua, label):
    assert push.device_label(ua) == label


def client_as(user_id):
    from dealcourier.web.routers import settings

    app = FastAPI()
    app.include_router(settings.router, prefix="/api")
    app.dependency_overrides[current_user_id] = lambda: user_id
    return TestClient(app)


def test_turning_alerts_on_registers_the_device_once(people):
    """The app sends its subscription again on every open: same endpoint, one row."""
    a = client_as(people["a"])
    sub = {"endpoint": FCM + "new", "keys": {"p256dh": "p", "auth": "s"}}
    first = a.post("/api/notifications/devices", json=sub,
                   headers={"user-agent": "Mozilla/5.0 (Linux; Android 15) Chrome/141.0 Mobile Safari/537.36"})
    again = a.post("/api/notifications/devices", json={**sub, "keys": {"p256dh": "p2", "auth": "s2"}})
    assert first.json()["id"] == again.json()["id"]
    devices = a.get("/api/notifications").json()["devices"]
    assert [d["label"] for d in devices if d["endpoint"] == FCM + "new"] == ["Browser"]   # the newest UA
    assert len(devices) == 3


def test_a_registration_must_be_a_push_service_with_keys(people):
    a = client_as(people["a"])
    assert "error" in a.post("/api/notifications/devices",
                             json={"endpoint": "https://example.org/x", "keys": {"p256dh": "p", "auth": "s"}}).json()
    assert "error" in a.post("/api/notifications/devices", json={"endpoint": FCM + "x", "keys": {}}).json()


def test_you_see_and_remove_only_your_own_devices(people):
    a, b = client_as(people["a"]), client_as(people["b"])
    listed = a.get("/api/notifications").json()
    assert sorted(d["endpoint"] for d in listed["devices"]) == sorted([APPLE + "a", FCM + "a"])
    assert listed["public_key"] == push.public_key()

    theirs = b.get("/api/notifications").json()["devices"][0]["id"]
    assert "error" in a.delete(f"/api/notifications/devices/{theirs}").json()
    assert endpoints(people["b"]) == [APPLE + "b"]
    mine = listed["devices"][0]["id"]
    assert a.delete(f"/api/notifications/devices/{mine}").json() == {"deleted": mine}
    assert len(endpoints(people["a"])) == 1


def test_alert_me_is_switched_per_hunt_and_per_person(people):
    a, b = client_as(people["a"]), client_as(people["b"])
    assert a.get("/api/notifications").json()["hunts"] == [people["hunt_a"]]
    assert b.get("/api/notifications").json()["hunts"] == []

    assert b.put(f"/api/notifications/hunts/{people['hunt_a']}", json={"on": True}).json() == {
        "hunt_id": people["hunt_a"], "on": True}
    assert b.get("/api/notifications").json()["hunts"] == [people["hunt_a"]]
    assert a.put(f"/api/notifications/hunts/{people['hunt_a']}", json={"on": False}).json()["on"] is False
    assert a.get("/api/notifications").json()["hunts"] == []
    assert b.get("/api/notifications").json()["hunts"] == [people["hunt_a"]]   # B's is B's own
    # Twice is the same as once.
    b.put(f"/api/notifications/hunts/{people['hunt_a']}", json={"on": True})
    assert b.get("/api/notifications").json()["hunts"] == [people["hunt_a"]]


def test_a_hunt_you_cannot_see_cannot_be_followed(people, per_user):
    b = client_as(people["b"])
    assert "error" in b.put(f"/api/notifications/hunts/{people['hunt_a']}", json={"on": True}).json()
    assert "error" in b.put("/api/notifications/hunts/999", json={"on": True}).json()
    assert b.get("/api/notifications").json()["hunts"] == []


def test_a_test_alert_says_how_many_devices_took_it(people, sent):
    a = client_as(people["a"])
    assert a.post("/api/notifications/test").json() == {"ok": True, "message": "Sent to 2 devices."}
    sent.fail[APPLE + "a"] = 500
    r = a.post("/api/notifications/test").json()
    assert r["ok"] is True and "1 of 2" in r["message"]

    session = get_session()
    session.query(PushDevice).delete()
    session.commit()
    session.close()
    r = a.post("/api/notifications/test").json()
    assert r["ok"] is False and "No device" in r["message"]


# ─── The server key ──────────────────────────────────────

def test_the_key_is_minted_once_and_kept_in_config(db, tmp_path):
    first = push.public_key()
    raw = get_config().vapid_private_key
    assert raw and raw in (tmp_path / "config.yaml").read_text(encoding="utf-8")
    # An uncompressed P-256 point: 65 bytes, 87 base64url characters.
    assert len(first) == 87 and push.public_key() == first

    load_config(str(tmp_path / "config.yaml"))   # a restart
    assert push.public_key() == first


def test_the_key_never_reaches_the_log(db, caplog):
    with caplog.at_level("INFO"):
        push.public_key()
    assert get_config().vapid_private_key not in caplog.text


# ─── Settings persistence ──────────────────────────────────────

def test_bool_and_float_values_round_trip_through_config(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "# keep me\n"
        "geo_lookups_enabled: false   # trailing\n"
        "ai_max_tokens: 4096\n",
        encoding="utf-8",
    )
    load_config(str(path))

    set_config_value("geo_lookups_enabled", True)
    set_config_value("ai_max_tokens", 8192)

    import yaml
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    # Must be a real YAML bool, not the string "True"
    assert data["geo_lookups_enabled"] is True
    assert data["ai_max_tokens"] == 8192
    assert "# keep me" in path.read_text(encoding="utf-8")
    assert "# trailing" in path.read_text(encoding="utf-8")


def test_secret_values_are_not_logged(tmp_path, caplog):
    path = tmp_path / "config.yaml"
    path.write_text('api_key: ""\n', encoding="utf-8")
    load_config(str(path))

    secret = "sk-or-SUPERSECRETTOKEN"
    with caplog.at_level("INFO"):
        set_config_value("api_key", secret)

    assert "SUPERSECRETTOKEN" not in caplog.text
    assert secret in path.read_text(encoding="utf-8")   # but it IS written


# ─── OpenRouter attribution ──────────────────────────────────────

def test_requests_carry_app_attribution_headers():
    """Without X-Title / HTTP-Referer, OpenRouter labels all usage "unknown"
    and per-app cost can't be broken out on its dashboard."""
    from unittest.mock import patch

    import httpx
    from dealcourier.ai.providers.openai_compatible_provider import (
        APP_TITLE, OpenAICompatibleProvider,
    )

    captured = {}

    class FakeClient:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, url, headers=None, json=None):
            captured["headers"] = headers
            return httpx.Response(
                200, json={"choices": [{"message": {"content": "{}"}}]},
                request=httpx.Request("POST", url),
            )

    with patch("httpx.Client", FakeClient):
        OpenAICompatibleProvider(api_key="k", base_url="https://openrouter.ai/api/v1") \
            .complete(system="s", user_content="u", model="m", max_tokens=10)

    assert captured["headers"]["X-Title"] == APP_TITLE
    assert captured["headers"]["HTTP-Referer"].startswith("https://")
    # Auth must survive the refactor into _headers()
    assert captured["headers"]["Authorization"] == "Bearer k"
