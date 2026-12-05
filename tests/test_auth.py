"""The sign-in gate.

This is what replaces Cloudflare Access, so the tests that matter are the ones
about what gets through it: the fail-closed default, the localhost carve-out,
and the exemptions that exist for a reason (/health, /auth/*, /mcp/*).
"""

import base64
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from dealcourier.config import get_config, set_config_value
from dealcourier.web import auth

LOCAL = {"host": "localhost:8000"}
REMOTE = {"host": "dealcourier.example.org"}


@pytest.fixture()
def client(db):
    """An app wired exactly like web.app: gate added first, session outermost."""
    app = FastAPI()
    app.middleware("http")(auth.auth_middleware)
    app.add_middleware(SessionMiddleware, **auth.session_settings())
    app.include_router(auth.router)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/")
    async def index():
        return {"page": "dashboard"}

    @app.get("/api/hunts")
    async def hunts():
        return {"hunts": []}

    @app.get("/mcp/{rest:path}")
    async def mcp(rest: str):
        return {"mcp": rest}

    return TestClient(app, follow_redirects=False)


def _configure():
    set_config_value("google_client_id", "cid.apps.googleusercontent.com")
    set_config_value("google_client_secret", "csecret")
    set_config_value("allowed_emails", "denecity.y@gmail.com")


# ─── Fail closed ──────────────────────────────────────────────────────

def test_remote_requests_are_refused_when_sign_in_is_unconfigured(client):
    """The default. A half-configured deployment must not serve the dashboard
    to the internet just because nobody finished setting it up."""
    assert not auth.is_configured()

    assert client.get("/", headers=REMOTE).status_code == 503
    assert client.get("/api/hunts", headers=REMOTE).status_code == 503


def test_credentials_without_an_allowlist_are_not_configured(db, allowlist_only):
    set_config_value("google_client_id", "cid")
    set_config_value("google_client_secret", "secret")
    assert auth.is_configured() is False, "an empty allowlist means nobody, not everybody"


# ─── What is exempt ───────────────────────────────────────────────────

def test_health_is_reachable_without_signing_in(client):
    """start.bat polls it to decide when to open the browser."""
    assert client.get("/health", headers=REMOTE).status_code == 200


def test_the_mcp_endpoint_is_exempt(client):
    """It authenticates with its own URL secret; a session cookie means nothing
    to an MCP client, and requiring one would break the connector."""
    _configure()
    r = client.get("/mcp/some-secret", headers=REMOTE)
    assert r.status_code == 200
    assert r.json() == {"mcp": "some-secret"}


def test_the_sign_in_routes_are_exempt(client):
    """Gating these behind sign-in would make signing in impossible."""
    _configure()
    assert client.get("/auth/login", headers=REMOTE).status_code == 307


# ─── Localhost ────────────────────────────────────────────────────────

def test_localhost_skips_sign_in(client):
    _configure()
    assert client.get("/", headers=LOCAL).status_code == 200
    assert client.get("/", headers={"host": "127.0.0.1:8000"}).status_code == 200


def test_localhost_can_be_required_to_sign_in_too(client):
    _configure()
    set_config_value("allow_local_without_login", False)
    assert client.get("/", headers=LOCAL).status_code == 303


@pytest.mark.parametrize("host,local", [
    ("localhost:8000", True),
    ("127.0.0.1", True),
    ("[::1]:8000", True),
    ("dealcourier.example.org", False),
    ("localhost.evil.com", False),
    ("", False),
])
def test_host_parsing(host, local):
    """The carve-out keys on the Host header, so its parsing is security-
    relevant: 'localhost.evil.com' must not read as localhost."""
    class _Req:
        headers = {"host": host}
    assert auth.is_local(_Req()) is local


# ─── Signed out ───────────────────────────────────────────────────────

def test_a_page_redirects_to_google_and_remembers_where_you_were(client):
    _configure()
    r = client.get("/", headers=REMOTE)
    assert r.status_code == 303
    assert r.headers["location"] == "/auth/login?next=/"


def test_an_api_call_gets_401_rather_than_a_redirect(client):
    """The dashboard polls these; a 303 to Google would be parsed as JSON."""
    _configure()
    r = client.get("/api/hunts", headers=REMOTE)
    assert r.status_code == 401
    assert r.json() == {"error": "Not signed in"}


def test_login_redirects_to_google_with_the_right_parameters(client):
    _configure()
    r = client.get("/auth/login?next=/engine", headers=REMOTE)
    assert r.status_code == 307
    location = r.headers["location"]
    assert location.startswith(auth.GOOGLE_AUTH_URL)
    assert "client_id=cid.apps.googleusercontent.com" in location
    assert "scope=openid+email" in location
    assert "%2Fauth%2Fcallback" in location


def test_login_is_unavailable_until_configured(client):
    assert client.get("/auth/login", headers=REMOTE).status_code == 503


# ─── Callback ─────────────────────────────────────────────────────────

def test_a_callback_without_matching_state_is_refused(client):
    """Nothing was stored in the session, so this is a forged callback."""
    _configure()
    r = client.get("/auth/callback?code=abc&state=made-up", headers=REMOTE)
    assert r.status_code == 400


def test_a_callback_carrying_an_error_is_refused(client):
    _configure()
    r = client.get("/auth/callback?error=access_denied", headers=REMOTE)
    assert r.status_code == 400


# ─── Allowlist ────────────────────────────────────────────────────────

def test_allowlist_is_normalised(db):
    set_config_value("allowed_emails", " Denecity.Y@Gmail.com , other@example.com ,")
    assert auth.allowed_emails() == {"denecity.y@gmail.com", "other@example.com"}


def test_a_session_for_a_removed_address_stops_working(db, allowlist_only):
    """Checked per request, so dropping someone from the allowlist signs them
    out now rather than whenever their cookie happens to expire."""
    set_config_value("allowed_emails", "denecity.y@gmail.com")

    class _Req:
        session = {"email": "denecity.y@gmail.com"}

    assert auth.current_user(_Req()) == "denecity.y@gmail.com"

    set_config_value("allowed_emails", "someone.else@example.com")
    assert auth.current_user(_Req()) is None


def test_open_sign_in_lets_any_verified_google_account_in(db):
    """Sign-in is open: whoever Google vouches for gets in, with full access,
    and becomes a user on first visit; credentials alone configure it."""
    from dealcourier import users

    set_config_value("google_client_id", "cid")
    set_config_value("google_client_secret", "secret")
    set_config_value("allowed_emails", "denecity.y@gmail.com")
    assert auth.is_configured()

    class _Req:
        session = {"email": "a.friend@gmail.com"}

    assert auth.current_user(_Req()) == "a.friend@gmail.com"
    friend = auth._resolve_user("a.friend@gmail.com")
    assert friend is not None and users.is_admin(friend)
    assert auth._resolve_user("a.friend@gmail.com") == friend          # made once
    token = users.issue_mcp_token(friend)
    assert users.user_id_for_mcp_token(token) == friend


# ─── ID token ─────────────────────────────────────────────────────────

def test_id_token_claims_are_decoded_including_unpadded_base64(db):
    claims = {"email": "denecity.y@gmail.com", "email_verified": True}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    token = f"header.{payload}.signature"

    assert auth._decode_id_token(token) == claims


def test_a_malformed_id_token_is_rejected(db):
    with pytest.raises(ValueError):
        auth._decode_id_token("not-a-jwt")


# ─── Bypass attempts ──────────────────────────────────────────────────

@pytest.mark.parametrize("path", [
    "/mcp/../api/hunts",
    "/mcp/../../api/hunts",
    "/mcp//../api/hunts",
    "/mcp/./../api/hunts",
    "/auth/../api/hunts",
    "/auth/../api/settings",
    "//api/hunts",
    r"/mcp/..\api/hunts",
])
def test_traversal_cannot_smuggle_a_protected_path_through_an_exempt_prefix(path):
    """These start with an exempt prefix but resolve somewhere protected. The
    router happens not to normalise, so nothing was reachable even before --
    but that is a property of a dependency, not a decision we made."""
    assert auth.is_public_path(path) is False


@pytest.mark.parametrize("path", ["/health", "/auth/login", "/mcp/abc", "/health/", "/sw.js",
                                  "/static/icon-192.png", "/static/badge-96.png", "/static/icon-180.png"])
def test_genuinely_public_paths_stay_public(path):
    assert auth.is_public_path(path) is True


@pytest.mark.parametrize("path", ["/static/js/app.js", "/static/sw.js", "/static/icon-512.png",
                                  "/static/../api/hunts", "/sw.js/../api/hunts"])
def test_only_the_alert_worker_and_its_icons_are_public(path):
    """Exact paths, not /static/ as a prefix: the dashboard's code stays
    behind sign-in."""
    assert auth.is_public_path(path) is False


@pytest.mark.parametrize("value,expected", [
    ("//evil.example.com", "/"),        # protocol-relative: leaves the site
    (r"/\evil.example.com", "/"),      # browsers normalise \ to /
    ("https://evil.example.com", "/"),
    ("http://evil.example.com", "/"),
    ("", "/"),
    ("/", "/"),
    ("/engine", "/engine"),
    ("/api/hunts?page=2", "/api/hunts?page=2"),
])
def test_next_cannot_redirect_off_site(value, expected):
    """Post-sign-in redirect target. 'Starts with a slash' is not the test it
    looks like, and an open redirect on an auth flow is a phishing primitive."""
    assert auth.safe_next(value) == expected


def test_the_session_cookie_is_secure_when_that_costs_nothing(db):
    """With the localhost carve-out on, no session is ever needed over plain
    http, so the Secure flag is free."""
    set_config_value("allow_local_without_login", True)
    assert auth.session_settings()["https_only"] is True

    # Turned off, local sign-in must work over http://localhost.
    set_config_value("allow_local_without_login", False)
    assert auth.session_settings()["https_only"] is False
