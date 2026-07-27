"""Notification gating, settings persistence, and the test-send path."""

from unittest.mock import MagicMock, patch

import pytest

from dealcourier.config import load_config, set_config_value
from dealcourier.db.models import Listing
from dealcourier.notifications.discord import (
    notification_blocked_reason,
    send_listing_notification,
    send_test_notification,
)


@pytest.fixture()
def cfg(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        'discord_enabled: true\n'
        'discord_webhook_url: "https://discord.com/api/webhooks/1/abc"\n',
        encoding="utf-8",
    )
    return load_config(str(path))


def listing(**kw):
    defaults = dict(
        platform="tutti", platform_id="1", title="thing", price=100,
        url="https://x.test/1", estimated_value=300, value_factor=3.0,
        distance_km=10.0,
    )
    return Listing(**{**defaults, **kw})


# ─── Gating ──────────────────────────────────────

def test_passes_when_everything_is_configured(cfg):
    assert notification_blocked_reason(listing()) is None


def test_blocked_when_disabled(cfg):
    cfg.discord_enabled = False
    assert "disabled" in notification_blocked_reason(listing())


def test_blocked_without_webhook(cfg):
    cfg.discord_webhook_url = ""
    assert "webhook" in notification_blocked_reason(listing())


def test_value_factor_threshold(cfg):
    cfg.discord_min_value_factor = 2.0
    assert notification_blocked_reason(listing(value_factor=2.5)) is None
    assert "below" in notification_blocked_reason(listing(value_factor=1.2))


def test_profit_threshold(cfg):
    cfg.discord_min_profit = 100
    assert notification_blocked_reason(listing(price=100, estimated_value=300)) is None
    assert "profit" in notification_blocked_reason(listing(price=100, estimated_value=150))


def test_distance_threshold(cfg):
    cfg.discord_max_distance_km = 25
    assert notification_blocked_reason(listing(distance_km=10)) is None
    assert "exceeds" in notification_blocked_reason(listing(distance_km=90))


# ─── Unknowns are suppressed, not waved through ──────────────

def test_unknown_distance_is_suppressed_when_a_bound_is_set(cfg):
    """You asked for 'within 25 km'; an unresolvable location is not known to
    qualify. Previously this filter was skipped and the alert went out."""
    cfg.discord_max_distance_km = 25
    assert "unknown" in notification_blocked_reason(listing(distance_km=None))


def test_unknown_distance_is_fine_when_no_bound_is_set(cfg):
    assert notification_blocked_reason(listing(distance_km=None)) is None


def test_unevaluated_listing_is_suppressed_when_profit_bound_is_set(cfg):
    cfg.discord_min_profit = 50
    assert "estimated value" in notification_blocked_reason(listing(estimated_value=None))


# ─── Alert shape ──────────────────────────────────────
# One alert used to run eight labelled fields plus the AI's full reasoning in
# the footer, which filled a phone screen. These pin the compact layout.

def sent_embed(listing_obj):
    """Capture the embed that would be posted, without touching the network."""
    with patch("dealcourier.notifications.discord.DiscordWebhook") as hook:
        hook.return_value.execute.return_value = MagicMock(status_code=204)
        assert send_listing_notification(listing_obj) is True
        return hook.return_value.add_embed.call_args[0][0]


def test_alert_carries_only_the_five_things_that_matter(cfg):
    embed = sent_embed(listing(
        title="RTX 4060", price=250, value_factor=2.4, distance_km=12.4,
        image_url="https://img.test/a.jpg",
        eval_reasoning="A very long explanation " * 50,
        confidence=0.9, estimated_value=600, location="Zurich",
    ))

    assert embed.title == "RTX 4060"
    assert embed.url == "https://x.test/1"
    assert embed.thumbnail["url"] == "https://img.test/a.jpg"
    assert "250 CHF" in embed.description
    assert "2.4x" in embed.description
    assert "12 km" in embed.description

    # Everything else is one tap away in the dashboard.
    assert not getattr(embed, "fields", [])
    assert getattr(embed, "footer", None) is None
    assert "explanation" not in (embed.description or "")


def test_alert_is_a_single_line(cfg):
    """Multi-line descriptions would defeat the point on a phone."""
    embed = sent_embed(listing(price=250, value_factor=2.4, distance_km=12.4))
    assert "\n" not in embed.description


def test_unknown_values_are_omitted_not_printed_as_na(cfg):
    """"N/A" costs the same width as a real number and carries none."""
    embed = sent_embed(listing(value_factor=None, distance_km=None,
                               estimated_value=None))
    assert embed.description == "**100 CHF**"


def test_free_listings_say_free(cfg):
    embed = sent_embed(listing(price=0, value_factor=None, distance_km=None))
    assert embed.description == "**Free**"


# ─── Test send ──────────────────────────────────────

def test_test_send_reports_missing_webhook(cfg):
    cfg.discord_webhook_url = ""
    ok, message = send_test_notification()
    assert ok is False and "No webhook" in message


def test_test_send_succeeds(cfg):
    with patch("dealcourier.notifications.discord.DiscordWebhook") as hook:
        hook.return_value.execute.return_value = MagicMock(status_code=204)
        ok, message = send_test_notification()
    assert ok is True and "delivered" in message


def test_test_send_warns_when_delivery_works_but_notifications_are_off(cfg):
    """The most confusing state: the webhook is fine, nothing ever arrives."""
    cfg.discord_enabled = False
    with patch("dealcourier.notifications.discord.DiscordWebhook") as hook:
        hook.return_value.execute.return_value = MagicMock(status_code=204)
        ok, message = send_test_notification()
    assert ok is True and "disabled" in message


@pytest.mark.parametrize("status,fragment", [
    (401, "revoked"),
    (404, "no longer exists"),
    (429, "Rate limited"),
    (500, "HTTP 500"),
])
def test_test_send_explains_http_errors(cfg, status, fragment):
    with patch("dealcourier.notifications.discord.DiscordWebhook") as hook:
        hook.return_value.execute.return_value = MagicMock(status_code=status, text="err")
        ok, message = send_test_notification()
    assert ok is False and fragment in message


# ─── Settings persistence ──────────────────────────────────────

def test_bool_and_float_values_round_trip_through_config(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "# keep me\n"
        "discord_enabled: false   # trailing\n"
        "discord_max_distance_km: 0.0\n",
        encoding="utf-8",
    )
    load_config(str(path))

    set_config_value("discord_enabled", True)
    set_config_value("discord_max_distance_km", 25.0)

    import yaml
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    # Must be a real YAML bool, not the string "True"
    assert data["discord_enabled"] is True
    assert data["discord_max_distance_km"] == 25.0
    assert "# keep me" in path.read_text(encoding="utf-8")
    assert "# trailing" in path.read_text(encoding="utf-8")


def test_secret_values_are_not_logged(tmp_path, caplog):
    path = tmp_path / "config.yaml"
    path.write_text('discord_webhook_url: ""\n', encoding="utf-8")
    load_config(str(path))

    secret = "https://discord.com/api/webhooks/123/SUPERSECRETTOKEN"
    with caplog.at_level("INFO"):
        set_config_value("discord_webhook_url", secret)

    assert "SUPERSECRETTOKEN" not in caplog.text
    assert secret in path.read_text(encoding="utf-8")   # but it IS written


# ─── OpenRouter attribution ──────────────────────────────────────

def test_requests_carry_app_attribution_headers():
    """Without X-Title / HTTP-Referer, OpenRouter labels all usage "unknown"
    and per-app cost can't be broken out on its dashboard."""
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


# ─── Per-hunt webhook routing ────────────────────────────────

def test_a_hunt_with_its_own_webhook_gets_its_own_channel(db):
    """One hunt's deals can land in their own Discord channel; everything else
    keeps using the global webhook."""
    from dealcourier.config import load_config
    from dealcourier.db.engine import get_session
    from dealcourier.db.models import SearchItem
    from dealcourier.notifications.discord import webhook_for
    from dealcourier.timeutil import utc_now

    cfg = load_config()
    cfg.discord_webhook_url = "https://discord.com/api/webhooks/global"

    session = get_session()
    try:
        own = SearchItem(name="own", discord_webhook_url="https://discord.com/api/webhooks/own",
                         created_at=utc_now(), updated_at=utc_now())
        shared = SearchItem(name="shared", created_at=utc_now(), updated_at=utc_now())
        session.add_all([own, shared])
        session.commit()
        own_id, shared_id = own.id, shared.id
    finally:
        session.close()

    assert webhook_for(listing(search_item_id=own_id)).endswith("/own")
    assert webhook_for(listing(search_item_id=shared_id)).endswith("/global")
    # Orphans have no hunt to ask, so they fall back too.
    assert webhook_for(listing(search_item_id=None)).endswith("/global")


def test_a_hunt_webhook_works_without_a_global_one(db):
    """Otherwise the global gate would block a hunt that is fully configured."""
    from dealcourier.config import load_config
    from dealcourier.db.engine import get_session
    from dealcourier.db.models import SearchItem
    from dealcourier.notifications.discord import notification_blocked_reason
    from dealcourier.timeutil import utc_now

    cfg = load_config()
    cfg.discord_enabled = True
    cfg.discord_webhook_url = ""

    session = get_session()
    try:
        item = SearchItem(name="own", discord_webhook_url="https://discord.com/api/webhooks/own",
                          created_at=utc_now(), updated_at=utc_now())
        session.add(item)
        session.commit()
        item_id = item.id
    finally:
        session.close()

    assert notification_blocked_reason(listing(search_item_id=item_id)) is None
    assert "no webhook" in notification_blocked_reason(listing(search_item_id=None))
