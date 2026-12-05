"""Triage: shortlist / unshortlist, dismiss, unpass / re-pass, seen, the
Shortlist board and notes.

Unpass and dismiss are different things and must stay that way: dismissing
hides a listing from the queue, unpassing corrects the model's verdict
(passed -> not passed) while the listing stays stored and findable.
"""

import pytest

from conftest import add_listing, as_admin, load_item
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dealcourier.db.engine import get_session

HUNT = 1  # the `search_item` fixture's hunt: every test gets a fresh database


@pytest.fixture()
def client(search_item):
    from dealcourier.web.routers import hunts

    app = FastAPI()
    app.include_router(hunts.router, prefix="/api")
    return TestClient(as_admin(app))


def add(hunt=HUNT, **kw) -> int:
    session = get_session()
    try:
        return add_listing(session, hunt, title="lamp", price=10, evaluated=True, **kw)
    finally:
        session.close()


def triage(client, lid, **body):
    return client.post(f"/api/listings/{lid}/triage", json=body).json()


def ids(client, query):
    return [r["id"] for r in client.get(f"/api/hunts/{HUNT}/items?{query}").json()["rows"]]


def test_unpass_keeps_the_listing_but_drops_the_pass(client):
    lid = add(passed_filters=True, is_relevant=True, value_factor=1.2)
    res = triage(client, lid, unpassed=True)
    assert res["passed"] is False and res["unpassed"] is True and res["dismissed"] is False

    assert lid not in ids(client, "show=passed")
    assert ids(client, "show=unpassed") == [lid]
    # Your decision, not a model failure or a near miss for the bar to reconsider.
    assert lid not in ids(client, "show=failed&show=near")


def test_repass_undoes_an_unpass_but_cannot_promote_a_model_failure(client):
    unpassed = add(passed_filters=True)
    triage(client, unpassed, unpassed=True)
    assert triage(client, unpassed, unpassed=False)["passed"] is True
    assert ids(client, "show=unpassed") == []

    failed = add(passed_filters=False)
    assert triage(client, failed, unpassed=False)["passed"] is False
    # And unpassing something that never passed records nothing.
    assert triage(client, failed, unpassed=True)["unpassed"] is False


def test_dismiss_is_not_unpass(client):
    lid = add(passed_filters=True)
    res = triage(client, lid, dismissed=True)
    assert res["dismissed"] is True and res["passed"] is True and res["unpassed"] is False


def test_shortlist_and_unshortlist(client):
    lid = add(passed_filters=True)
    assert triage(client, lid, shortlisted=True)["shortlisted"] is True
    assert ids(client, "show=shortlisted") == [lid]
    res = triage(client, lid, shortlisted=False)
    assert res["shortlisted"] is False and res["passed"] is True
    assert ids(client, "show=shortlisted") == []
    assert load_item(HUNT, lid).shortlisted_at is None


def test_triage_is_per_hunt_when_a_hunt_is_named(client):
    """One listing, two of your hunts: each hunt keeps its own triage."""
    from dealcourier.db import hunts
    from dealcourier.db.models import SearchItem

    session = get_session()
    other = SearchItem(name="Other", platforms=["tutti"])
    session.add(other)
    session.commit()
    other_id = other.id
    lid = add(passed_filters=True)
    hunts.match(session, other_id, {lid: {}})
    session.commit()
    session.close()

    client.post(f"/api/listings/{lid}/triage?hunt_id={other_id}", json={"dismissed": True})
    assert load_item(other_id, lid).dismissed_at is not None
    assert load_item(HUNT, lid).dismissed_at is None
    # Without a hunt it applies wherever you have the listing.
    triage(client, lid, shortlisted=True)
    assert load_item(other_id, lid).shortlisted_at and load_item(HUNT, lid).shortlisted_at


def test_seen_board_stage_and_notes_are_kept(client):
    from dealcourier.db.models import TriageLog

    lid = add(passed_filters=True)
    assert ids(client, "unseen=true") == [lid]
    assert triage(client, lid, seen=True)["seen"] is True
    assert ids(client, "unseen=true") == []
    triage(client, lid, shortlisted=True)
    assert triage(client, lid, stage="viewing")["stage"] == "viewing"
    assert "error" in triage(client, lid, stage="married")
    triage(client, lid, note="Viewing on Tuesday")
    detail = client.get(f"/api/hunts/{HUNT}/items/{lid}").json()
    assert [(e["action"], e["note"]) for e in detail["log"]] == [
        ("shortlist", None), ("stage viewing", None), ("note", "Viewing on Tuesday")]
    # Seeing a listing is not an action worth a log row.
    session = get_session()
    assert session.query(TriageLog).count() == 3
    session.close()


def test_analytics_rows_and_start_screen_trend(client):
    passed = add(passed_filters=True, is_relevant=True, value_factor=1.2)
    add(passed_filters=False)
    data = client.get(f"/api/hunts/{HUNT}/analytics?days=7").json()
    rows = [dict(zip(data["fields"], r)) for r in data["rows"]]
    assert len(rows) == 2 and all(r["at"] <= data["now"] for r in rows)
    assert all(r["source"] for r in rows)
    assert any(r["state"] == "passed" for r in rows)
    triage(client, passed, shortlisted=True)
    data = client.get(f"/api/hunts/{HUNT}/analytics?days=7").json()
    assert sum(r[data["fields"].index("shortlisted")] for r in data["rows"]) == 1

    card = next(h for h in client.get("/api/hunts").json() if h["id"] == HUNT)
    assert len(card["trend"]) == 14 and card["trend"][-1][0] == 2


def test_label_filter_and_rows_carry_the_latest_label(client):
    good, other = add(passed_filters=True, is_relevant=True), add(passed_filters=True, is_relevant=True)
    client.post(f"/api/hunts/{HUNT}/items/{good}/label", json={"label": "bad"})
    client.post(f"/api/hunts/{HUNT}/items/{good}/label", json={"label": "good", "tags": ["Wrong area"]})
    rows = {r["id"]: r["label"] for r in client.get(f"/api/hunts/{HUNT}/items").json()["rows"]}
    assert rows == {good: "good", other: None}   # the latest label wins
    assert ids(client, "label=good") == [good]
    assert ids(client, "label=bad") == []
    assert ids(client, "label=unrated") == [other]
    detail = client.get(f"/api/hunts/{HUNT}/items/{good}").json()
    assert detail["label"]["tags"] == ["wrong_area"] and "not_relevant" in detail["tag_suggestions"]
