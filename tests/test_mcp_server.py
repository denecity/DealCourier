"""The MCP hunt-management tools.

These are the write path an assistant uses instead of the Hunts tab, so the
things worth pinning are that a hunt created here is indistinguishable from one
made in the UI, and that the guards against silently-wrong input hold.
"""

import pytest

from mcp.server.mcpserver.exceptions import ToolError

from dealcourier.db.engine import get_session
from dealcourier.db.models import SearchItem
from dealcourier.mcp_server import (
    create_hunt,
    get_hunt,
    list_hunts,
    update_hunt,
)


FULL = dict(
    name="Home server / mini PC",
    platforms=["tutti", "ricardo", "anibis"],
    eval_hint="Small x86 machines usable as an always-on home server.",
    knowledge_base="# Swiss used market\n\nThinkCentre Tiny: 80-130 CHF.",
    custom_filters=["Is this a mini PC and not a component?", "Is it working?"],
    search_terms_specific_prompt="ThinkCentre M720q, OptiPlex Micro, NUC8i5",
    search_terms_general_prompt="Mini PC, Homeserver, thin client",
    search_terms_specific_count=110,
    search_terms_general_count=90,
    max_price=300,
    min_profit=40,
    min_value_factor=1.4,
    max_distance_km=30,
    include_auctions=True,
    include_free=False,
)


def test_create_hunt_persists_every_field(db):
    created = create_hunt(**FULL)["created"]

    stored = get_hunt(created["id"])
    assert stored["name"] == FULL["name"]
    assert stored["platforms"] == FULL["platforms"]
    assert stored["eval_hint"] == FULL["eval_hint"]
    assert stored["knowledge_base"] == FULL["knowledge_base"]
    assert stored["custom_filters"] == FULL["custom_filters"]
    assert stored["search_terms_specific_count"] == 110
    assert stored["max_price"] == 300
    assert stored["min_profit"] == 40
    assert stored["min_value_factor"] == 1.4
    assert stored["max_distance_km"] == 30
    assert stored["include_free"] is False


def test_a_created_hunt_is_enabled_and_visible_to_the_scheduler(db):
    """A hunt that does not scrape is not a hunt, so this is the real contract."""
    hunt_id = create_hunt(name="Resin printers")["created"]["id"]

    session = get_session()
    try:
        item = session.get(SearchItem, hunt_id)
        assert item is not None
        assert item.enabled is True
        assert item.platforms == ["tutti"]
        # Generated lazily on the first scrape; creating a hunt must not spend
        # an AI call.
        assert not item.cached_search_terms
    finally:
        session.close()


def test_create_hunt_rejects_an_unknown_marketplace(db):
    """Otherwise the hunt just silently never scrapes that marketplace."""
    with pytest.raises(ToolError, match="ricardo"):
        create_hunt(name="Typo", platforms=["tutti", "ricrado"])

    assert list_hunts()["count"] == 0, "nothing should have been written"


def test_create_hunt_refuses_a_duplicate_name_unless_told_otherwise(db):
    first = create_hunt(name="Mini PCs")["created"]["id"]

    with pytest.raises(ToolError, match=f"id {first}"):
        create_hunt(name="mini pcs")  # case-insensitive: same hunt, in effect

    create_hunt(name="Mini PCs", allow_duplicate_name=True)
    assert list_hunts()["count"] == 2


def test_create_hunt_requires_a_name(db):
    with pytest.raises(ToolError, match="needs a name"):
        create_hunt(name="   ")


def test_list_hunts_summarises_without_the_bulky_fields(db):
    create_hunt(**FULL)
    row = list_hunts()["hunts"][0]

    assert row["name"] == FULL["name"]
    assert row["filter_questions"] == 2
    assert row["term_pool_size"] == 0
    # The knowledge base is ~900 words in real use; it has no business in a
    # listing.
    assert "knowledge_base" not in row
    assert "cached_search_terms" not in row


def test_get_hunt_summarises_the_term_pool_by_default(db):
    hunt_id = create_hunt(name="Mini PCs")["created"]["id"]
    session = get_session()
    try:
        item = session.get(SearchItem, hunt_id)
        item.cached_search_terms = [f"term {i}" for i in range(200)]
        session.commit()
    finally:
        session.close()

    brief = get_hunt(hunt_id)
    assert brief["term_pool_size"] == 200
    assert len(brief["term_pool_sample"]) == 8
    assert "term_pool" not in brief

    full = get_hunt(hunt_id, include_terms=True)
    assert len(full["term_pool"]) == 200


def test_get_hunt_on_a_missing_id_is_an_error(db):
    with pytest.raises(ToolError, match="No hunt with id 999"):
        get_hunt(999)


def test_update_hunt_changes_only_what_was_passed(db):
    hunt_id = create_hunt(**FULL)["created"]["id"]

    result = update_hunt(hunt_id, max_price=400)
    assert result["fields_changed"] == ["max_price"]

    after = get_hunt(hunt_id)
    assert after["max_price"] == 400
    # Everything else must survive untouched.
    assert after["min_value_factor"] == 1.4
    assert after["eval_hint"] == FULL["eval_hint"]
    assert after["custom_filters"] == FULL["custom_filters"]


def test_update_hunt_clears_a_threshold_on_request(db):
    """`clear` exists because an omitted argument and an explicit null are the
    same thing over MCP, so null cannot mean "unset this"."""
    hunt_id = create_hunt(**FULL)["created"]["id"]

    update_hunt(hunt_id, clear=["max_distance_km"])

    assert get_hunt(hunt_id)["max_distance_km"] is None


def test_update_hunt_can_disable_a_hunt(db):
    hunt_id = create_hunt(name="Mini PCs")["created"]["id"]
    update_hunt(hunt_id, enabled=False)
    assert get_hunt(hunt_id)["enabled"] is False


def test_update_hunt_rejects_an_empty_call(db):
    hunt_id = create_hunt(name="Mini PCs")["created"]["id"]
    with pytest.raises(ToolError, match="Nothing to change"):
        update_hunt(hunt_id)


def test_update_hunt_rejects_clearing_something_that_cannot_be_null(db):
    hunt_id = create_hunt(name="Mini PCs")["created"]["id"]
    with pytest.raises(ToolError, match="cannot be cleared"):
        update_hunt(hunt_id, clear=["name"])


def test_update_hunt_on_a_missing_id_is_an_error(db):
    with pytest.raises(ToolError, match="No hunt with id 999"):
        update_hunt(999, max_price=100)
