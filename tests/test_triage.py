"""Triage: shortlist / unshortlist, dismiss, unpass / re-pass.

Unpass and dismiss are different things and must stay that way: dismissing
hides a listing from the queue, unpassing corrects the model's verdict
(passed -> not passed) while the listing stays stored and findable.
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dealcourier.db.engine import get_session
from dealcourier.db.models import Listing


@pytest.fixture()
def client(db):
    from dealcourier.web.routers import dashboard, hunts

    app = FastAPI()
    app.include_router(dashboard.router, prefix="/api")
    app.include_router(hunts.router, prefix="/api")
    return TestClient(app)


def add(**kw) -> int:
    session = get_session()
    try:
        n = session.query(Listing).count()
        listing = Listing(**{"platform": "tutti", "platform_id": f"t{n}", "title": "lamp",
                             "price": 10, "url": "u", "evaluated": True, **kw})
        session.add(listing)
        session.commit()
        return listing.id
    finally:
        session.close()


def triage(client, lid, **body):
    return client.post(f"/api/listings/{lid}/triage", json=body).json()


def ids(client, query):
    return [l["id"] for l in client.get(f"/api/listings?{query}").json()["listings"]]


def test_unpass_keeps_the_listing_but_drops_the_pass(client):
    lid = add(passed_filters=True, is_relevant=True, value_factor=1.2)
    res = triage(client, lid, unpassed=True)
    assert res["passed"] is False and res["unpassed"] is True and res["dismissed"] is False

    assert lid not in ids(client, "verdict=passed")
    assert ids(client, "verdict=unpassed") == [lid]
    # Still a normal, visible listing -- not hidden like a dismissed one.
    assert lid in ids(client, "")
    # Your decision, not a near miss for the thresholds to reconsider.
    assert lid not in ids(client, "verdict=near_miss")


def test_repass_undoes_an_unpass_but_cannot_promote_a_model_failure(client):
    unpassed = add(passed_filters=True)
    triage(client, unpassed, unpassed=True)
    assert triage(client, unpassed, unpassed=False)["passed"] is True
    assert ids(client, "verdict=unpassed") == []

    failed = add(passed_filters=False)
    assert triage(client, failed, unpassed=False)["passed"] is False
    # And unpassing something that never passed records nothing.
    assert triage(client, failed, unpassed=True)["unpassed"] is False


def test_dismiss_is_not_unpass(client):
    lid = add(passed_filters=True)
    res = triage(client, lid, dismissed=True)
    assert res["dismissed"] is True and res["passed"] is True and res["unpassed"] is False


def test_legacy_unpass_endpoint_records_it_the_same_way(client):
    lid = add(passed_filters=True)
    assert client.post(f"/api/listings/{lid}/unpass").json() == {"status": "unpassed", "id": lid}
    assert ids(client, "verdict=unpassed") == [lid]


def test_shortlist_and_unshortlist(client):
    lid = add(passed_filters=True)
    assert triage(client, lid, shortlisted=True)["shortlisted"] is True
    assert ids(client, "verdict=shortlisted") == [lid]
    res = triage(client, lid, shortlisted=False)
    assert res["shortlisted"] is False and res["passed"] is True
    assert ids(client, "verdict=shortlisted") == []
    session = get_session()
    assert session.get(Listing, lid).shortlisted_at is None
    session.close()
