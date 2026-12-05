"""Mounting the MCP endpoint into the dashboard app, one URL per user.

The token in the path is the only thing standing between the public internet
and a tool that rewrites hunts, so the cases worth pinning are the ones where
it is absent, wrong, revoked or someone else's.
"""

import json
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dealcourier import users
from dealcourier.config import get_config, set_config_value
from dealcourier.db.engine import get_session
from dealcourier.web import mcp_mount

A, B = "a@example.org", "b@example.org"


@pytest.fixture()
def two_users(db):
    set_config_value("allowed_emails", f"{A}, {B}")
    session = get_session()
    try:
        users.sync(session)
        return users.user_id_for_email(session, A), users.user_id_for_email(session, B)
    finally:
        session.close()


@pytest.fixture()
def client(db):
    @asynccontextmanager
    async def lifespan(app):
        async with mcp_mount.lifespan():
            yield

    app = FastAPI(lifespan=lifespan)
    mcp_mount.mount(app)
    with TestClient(app, base_url="http://localhost") as c:
        yield c
    mcp_mount._mounted = False


HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def rpc(client, token, method, params=None, session_id=None, id=1):
    """One JSON-RPC call over streamable HTTP; returns (status, result, session)."""
    headers = dict(HEADERS, **({"mcp-session-id": session_id} if session_id else {}))
    body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if id is not None:
        body["id"] = id
    res = client.post(f"/mcp/{token}", headers=headers, json=body)
    data = None
    for line in res.text.splitlines():
        if line.startswith("data:"):
            data = json.loads(line[5:])
    if data is None and res.text and res.headers.get("content-type", "").startswith("application/json"):
        data = res.json()
    return res.status_code, data, res.headers.get("mcp-session-id") or session_id


def call_tool(client, token, name, arguments):
    status, _, sid = rpc(client, token, "initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"}})
    assert status == 200
    rpc(client, token, "notifications/initialized", session_id=sid, id=None)
    status, data, _ = rpc(client, token, "tools/call",
                          {"name": name, "arguments": arguments}, session_id=sid, id=2)
    assert status == 200
    result = data["result"]
    if result.get("isError"):
        return True, result["content"][0]["text"]
    return False, result.get("structuredContent") or json.loads(result["content"][0]["text"])


def test_an_unknown_token_is_a_404(client, two_users):
    for token in ("", "nope", "x" * 43, "a/b"):
        assert client.post(f"/mcp/{token}", headers=HEADERS, json={}).status_code == 404


def test_a_users_token_sees_only_their_hunts(client, two_users, monkeypatch, per_user):
    from dealcourier.mcp_server import create_hunt

    a, b = two_users
    token_a, token_b = users.issue_mcp_token(a), users.issue_mcp_token(b)
    monkeypatch.setenv("DEALCOURIER_USER", B)    # stdio as B: lands in B's hunts
    create_hunt(name="B's bikes")
    monkeypatch.setenv("DEALCOURIER_USER", A)
    mine = create_hunt(name="A's lamps")["created"]["id"]

    error, listed = call_tool(client, token_b, "list_hunts", {})
    assert not error and [h["name"] for h in listed["hunts"]] == ["B's bikes"]
    error, _ = call_tool(client, token_b, "get_hunt", {"hunt_id": mine})
    assert error
    error, _ = call_tool(client, token_b, "update_hunt", {"hunt_id": mine, "name": "mine now"})
    assert error

    error, listed = call_tool(client, token_a, "list_hunts", {})
    assert not error and [h["name"] for h in listed["hunts"]] == ["A's lamps"]


def test_a_new_token_revokes_the_old_one(client, two_users):
    a, _ = two_users
    old = users.issue_mcp_token(a)
    users.issue_mcp_token(a)
    assert users.user_id_for_mcp_token(old) is None
    assert client.post(f"/mcp/{old}", headers=HEADERS, json={}).status_code == 404


def test_removing_a_user_from_the_allowlist_revokes_their_token(two_users, allowlist_only):
    _, b = two_users
    token = users.issue_mcp_token(b)
    set_config_value("allowed_emails", A)
    assert users.user_id_for_mcp_token(token) is None


def test_only_the_hash_is_stored(two_users):
    a, _ = two_users
    token = users.issue_mcp_token(a)
    session = get_session()
    try:
        from dealcourier.db.models import User
        assert token not in session.get(User, a).mcp_token_hash
    finally:
        session.close()


def test_allowed_hosts_include_the_public_name_and_localhost(db):
    """cloudflared forwards the public hostname, and the SDK rejects a Host it
    was not told about -- so leaving it out 421s every tunnelled request."""
    set_config_value("mcp_allowed_hosts", "dealcourier.example.org")

    hosts = mcp_mount._allowed_hosts(get_config())

    assert "dealcourier.example.org" in hosts
    assert "localhost" in hosts
    assert f"127.0.0.1:{get_config().port}" in hosts


def test_allowed_hosts_accepts_several_names(db):
    set_config_value("mcp_allowed_hosts", "a.example.org, b.example.org")
    hosts = mcp_mount._allowed_hosts(get_config())
    assert "a.example.org" in hosts
    assert "b.example.org" in hosts
