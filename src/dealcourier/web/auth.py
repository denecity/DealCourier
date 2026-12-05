"""Google sign-in for the dashboard.

Replaces the Cloudflare Access perimeter with auth the application owns, so the
app is safe to publish on its own and one path (the MCP endpoint, which carries
its own per-user token) can be exempted without poking a hole in someone else's policy.

Standard OIDC authorization-code flow, done with httpx rather than an OAuth
library: it is one redirect and one POST, and the ID token arrives straight from
Google's token endpoint over TLS. That direct channel is what authenticates it
(OIDC §3.1.3.7 permits skipping signature verification exactly here), so the
payload is only decoded, never verified against JWKS -- and no dependency is
needed to do it.

Fails CLOSED: with no client id, no secret or an empty allowlist, every
non-local request is refused. A misconfiguration that silently served the
dashboard to the internet is the one outcome worth engineering against, and
localhost still works, so there is always a way back in to fix it.
"""

import base64
import binascii
import json
import logging
import posixpath
import re
import secrets
from urllib.parse import quote, urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from dealcourier import users
from dealcourier.config import get_config
from dealcourier.db.engine import get_session

logger = logging.getLogger("dealcourier.web.auth")

router = APIRouter(tags=["auth"])

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"

# Reachable without signing in.
#   /health    -- start.bat polls it to know when to open the browser
#   /auth/...  -- the sign-in flow itself, or there is no way to sign in
#   /mcp/...   -- authenticated by the per-user token in its URL; a Google
#                 session cookie is meaningless to an MCP client
#   /sw.js     -- the alert worker. A browser refuses a worker script that
#                 answers with a redirect, so an expired session would leave
#                 the phone on the old one for good
#   the icons  -- fetched by the phone itself (Home Screen, notifications),
#                 not always with the session cookie
PUBLIC_PATHS = frozenset({"/health", "/sw.js", "/static/icon-180.png", "/static/icon-192.png",
                          "/static/badge-96.png"})
PUBLIC_PREFIXES = ("/auth/", "/mcp/")

LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})


def _host(request: Request) -> str:
    """The Host header without its port, lowercased."""
    host = (request.headers.get("host") or "").strip().lower()
    if host.startswith("["):  # IPv6 literal, e.g. [::1]:8000
        return host.split("]")[0] + "]"
    return host.split(":")[0]


def is_local(request: Request) -> bool:
    """Whether this request came in over a loopback hostname.

    Keyed on the Host header rather than the client IP on purpose: cloudflared
    connects to the app from 127.0.0.1, so by source address every tunnelled
    request looks local and an IP check would exempt the entire internet. The
    public hostname is how Cloudflare routes to the tunnel in the first place,
    so a request that reaches us claiming Host: localhost did not come through
    it.
    """
    return _host(request) in LOCAL_HOSTS


def allowed_emails() -> set[str]:
    return set(users.allowed_emails())


def is_configured() -> bool:
    cfg = get_config()
    return bool(
        (cfg.google_client_id or "").strip()
        and (cfg.google_client_secret or "").strip()
        and (users.OPEN_SIGN_IN or allowed_emails())
    )


def normalized_path(path: str) -> str:
    """Collapse `.`, `..` and duplicate slashes before anything is matched.

    Without this the exempt prefixes can be used to smuggle a protected path:
    `/mcp/../api/hunts` starts with `/mcp/`, so the gate would wave it through
    and only the router declining to normalise would stop it reaching the API.
    That is safety borrowed from a dependency's current behaviour, which is not
    the kind of thing to bet an unauthenticated internet endpoint on.
    """
    # Backslashes first: Windows-style separators must not survive into the
    # comparison, and some clients send them.
    collapsed = posixpath.normpath(re.sub(r"/+", "/", path.replace("\\", "/")))
    return collapsed if collapsed.startswith("/") else "/" + collapsed


def is_public_path(path: str) -> bool:
    path = normalized_path(path)
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


def safe_next(value: str) -> str:
    r"""A same-site destination, or "/".

    `//evil.example.com` and `/\evil.example.com` are protocol-relative and
    browser-normalised URLs respectively: both start with "/" and both leave
    the site, so "starts with a slash" is not the test it looks like.
    """
    if (
        not value
        or not value.startswith("/")
        or value.startswith("//")
        or "\\" in value
        or "://" in value
    ):
        return "/"
    return value


def current_user(request: Request) -> str | None:
    """The signed-in address, or None.

    Re-checked against the allowlist on every request rather than trusted from
    the cookie, so removing someone from `allowed_emails` logs them out at once
    instead of whenever their session happens to expire.
    """
    try:
        email = request.session.get("email")
    except AssertionError:
        # SessionMiddleware not installed (it is only added when configured).
        return None
    if users.may_sign_in(email):
        return email
    return None


def _redirect_uri(request: Request) -> str:
    """Where Google sends the browser back.

    Built from the incoming request so the same deployment works on localhost
    and behind the tunnel without a second config value. uvicorn honours
    X-Forwarded-Proto from 127.0.0.1, which is where cloudflared connects from,
    so this comes out https in public use.
    """
    return str(request.url_for("auth_callback"))


def _decode_id_token(id_token: str) -> dict:
    """Read the claims out of a Google ID token without verifying its signature.

    Safe only because this token was just fetched directly from Google's token
    endpoint over TLS, rather than accepted from the browser. Do not reuse this
    for a token that arrived any other way.
    """
    try:
        payload = id_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)  # restore base64url padding
        return json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError, binascii.Error) as e:
        raise ValueError(f"Malformed ID token: {e}") from e


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    """A self-contained page.

    Inline styles because /static is behind the very check that sends people
    here: a sign-in page that cannot load its own stylesheet is worse than one
    that never needed it.
    """
    return HTMLResponse(
        status_code=status,
        content=(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>{title} · DealCourier</title>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<style>"
            "body{background:#0f1115;color:#e6e6e6;font:15px/1.6 system-ui,sans-serif;"
            "display:flex;min-height:100vh;margin:0;align-items:center;justify-content:center}"
            ".card{background:#171a21;border:1px solid #262a33;border-radius:14px;"
            "padding:34px 38px;max-width:420px;text-align:center}"
            "h1{font-size:19px;margin:0 0 10px}p{color:#9aa0ab;margin:0 0 20px}"
            "a.btn{display:inline-block;background:#e6e6e6;color:#0f1115;text-decoration:none;"
            "padding:10px 20px;border-radius:9px;font-weight:600}"
            "</style></head><body><div class='card'>"
            f"{body}"
            "</div></body></html>"
        ),
    )


def session_settings() -> dict:
    """Arguments for SessionMiddleware, minting the signing key on first run.

    Persisted rather than random-per-start so a restart does not sign you out,
    and so the two are the same key across a reload.
    """
    from dealcourier.config import set_config_value

    cfg = get_config()
    secret = (cfg.session_secret or "").strip()
    if not secret:
        secret = secrets.token_urlsafe(32)
        try:
            set_config_value("session_secret", secret)
            logger.info("Generated a session_secret and saved it to config.yaml")
        except Exception as e:  # read-only config, odd permissions, ...
            logger.warning(f"Could not persist session_secret ({e}); sessions "
                           f"will not survive a restart")
    return {
        "secret_key": secret,
        "session_cookie": "dealcourier_session",
        # The OAuth callback arrives as a cross-site GET, which "strict" drops.
        "same_site": "lax",
        # Secure whenever it costs nothing. With the localhost carve-out on,
        # no session is ever needed over plain http, so the flag is free. Turn
        # the carve-out off and local sign-in has to work on http://localhost,
        # which a Secure cookie would silently break.
        "https_only": bool(cfg.allow_local_without_login),
        "max_age": 30 * 24 * 3600,
    }


@router.get("/auth/login")
async def auth_login(request: Request, next: str = "/"):
    """Send the browser to Google."""
    cfg = get_config()
    if not is_configured():
        return _page(
            "Sign-in not configured",
            "<h1>Sign-in is not configured</h1><p>Set google_client_id, "
            "google_client_secret and allowed_emails in config.yaml, then "
            "restart DealCourier.</p>",
            status=503,
        )

    # CSRF: the state we send must come back, and it lives in the signed cookie
    # so a forged callback cannot produce a matching one.
    state = secrets.token_urlsafe(24)
    request.session["oauth_state"] = state
    # Only ever a same-site path, so a crafted ?next= cannot bounce someone to
    # another site the moment they finish signing in.
    request.session["oauth_next"] = safe_next(next)

    params = {
        "client_id": cfg.google_client_id.strip(),
        "redirect_uri": _redirect_uri(request),
        "response_type": "code",
        "scope": "openid email",
        "state": state,
        "prompt": "select_account",
    }
    return RedirectResponse(f"{GOOGLE_AUTH_URL}?{urlencode(params)}")


@router.get("/auth/callback", name="auth_callback")
async def auth_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    """Exchange the code, check the address, start the session."""
    cfg = get_config()

    if error:
        return _page("Sign-in failed", f"<h1>Google refused the sign-in</h1><p>{error}</p>", 400)

    expected = request.session.pop("oauth_state", None)
    # Re-checked on the way out as well as the way in: the cookie is signed, but
    # validating a redirect target at exactly the point of use costs nothing.
    next_url = safe_next(request.session.pop("oauth_next", "/"))
    if not state or not expected or not secrets.compare_digest(state, expected):
        return _page(
            "Sign-in failed",
            "<h1>Sign-in could not be verified</h1>"
            "<p>The request did not match the one that started it. Try again.</p>"
            "<a class='btn' href='/auth/login'>Retry</a>",
            400,
        )
    if not code:
        return _page("Sign-in failed", "<h1>No authorization code</h1>", 400)

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                GOOGLE_TOKEN_URL,
                data={
                    "code": code,
                    "client_id": cfg.google_client_id.strip(),
                    "client_secret": cfg.google_client_secret.strip(),
                    "redirect_uri": _redirect_uri(request),
                    "grant_type": "authorization_code",
                },
            )
            response.raise_for_status()
            claims = _decode_id_token(response.json()["id_token"])
    except (httpx.HTTPError, KeyError, ValueError) as e:
        logger.warning(f"Token exchange failed: {e}")
        return _page("Sign-in failed", "<h1>Could not reach Google</h1><p>Try again.</p>", 502)

    # Belt and braces. The token came straight from Google's token endpoint in
    # exchange for our own client id and secret, so it cannot be for another
    # audience -- but checking costs two lines, and it means a future refactor
    # that starts accepting tokens from somewhere less trustworthy fails loudly
    # instead of silently accepting anyone's.
    if claims.get("aud") != cfg.google_client_id.strip():
        logger.warning("ID token audience did not match this client")
        return _page("Sign-in failed", "<h1>That token was not issued for this app</h1>", 403)
    if claims.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
        logger.warning(f"Unexpected ID token issuer: {claims.get('iss')!r}")
        return _page("Sign-in failed", "<h1>Unexpected token issuer</h1>", 403)

    email = (claims.get("email") or "").lower()
    # email_verified matters: without it a Google account could carry an
    # address it never proved it owns, and the allowlist is addresses.
    if not email or not claims.get("email_verified"):
        return _page("Sign-in failed", "<h1>That account has no verified address</h1>", 403)

    if not users.may_sign_in(email):
        logger.warning(f"Refused sign-in for {email}")
        return _page(
            "Not allowed",
            f"<h1>{email} is not allowed here</h1>"
            "<p>Add it to allowed_emails in config.yaml if it should be.</p>",
            403,
        )

    request.session["email"] = email
    logger.info(f"Signed in: {email}")
    return RedirectResponse(next_url, status_code=303)


@router.get("/auth/logout")
async def auth_logout(request: Request):
    request.session.clear()
    return _page(
        "Signed out",
        "<h1>Signed out</h1><p>See you.</p><a class='btn' href='/'>Sign in again</a>",
    )


def _resolve_user(email: str | None) -> int | None:
    """The user id for a signed-in address, or the admin's for an anonymous
    localhost request (the carve-out is the owner at their own machine)."""
    session = get_session()
    try:
        if email:
            user_id = users.user_id_for_email(session, email)
            if user_id is None:  # added to allowed_emails since the last start
                users.sync(session)
                user_id = users.user_id_for_email(session, email)
            if user_id is None and users.may_sign_in(email):   # open sign-in: first visit
                user_id = users.ensure_user(session, email)
            return user_id
        return users.admin_id(session)
    finally:
        session.close()


def current_user_id(request: Request) -> int:
    """FastAPI dependency: who is asking. Set by the gate below; absent means
    the request never went through it, which must not mean "anyone"."""
    user_id = getattr(request.state, "user_id", None)
    if user_id is None:
        raise HTTPException(401, "Not signed in")
    return user_id


def require_admin(user_id: int = Depends(current_user_id)) -> int:
    """For global settings: AI key, schedule, prompts, logs."""
    if not users.is_admin(user_id):
        raise HTTPException(403, "Only the admin can change this")
    return user_id


@router.get("/api/me")
def me(user_id: int = Depends(current_user_id)):
    return users.describe(user_id)


@router.post("/api/me/mcp-token")
def new_mcp_token(request: Request, user_id: int = Depends(current_user_id)):
    """Issue this user's MCP connector URL, revoking the previous one. The
    token is shown once; only its hash is stored."""
    token = users.issue_mcp_token(user_id)
    return {"url": f"{request.base_url}mcp/{token}"}


async def auth_middleware(request: Request, call_next):
    """Refuse anything that is neither public, local, nor signed in, and
    record who is asking for the routes behind the gate."""
    path = request.url.path

    if is_public_path(path):
        return await call_next(request)

    if get_config().allow_local_without_login and is_local(request):
        request.state.user_id = _resolve_user(current_user(request))
        return await call_next(request)

    if not is_configured():
        # Fail closed. Localhost still works, so this is recoverable.
        return _page(
            "Sign-in not configured",
            "<h1>Sign-in is not configured</h1>"
            "<p>This dashboard refuses remote requests until "
            "google_client_id, google_client_secret and allowed_emails are "
            "set in config.yaml.</p>",
            status=503,
        )

    if current_user(request) is None:
        if path.startswith("/api/"):
            # The dashboard polls these; a redirect to Google would be parsed
            # as JSON and fail confusingly.
            return JSONResponse({"error": "Not signed in"}, status_code=401)
        return RedirectResponse(
            f"/auth/login?next={quote(path, safe='/')}", status_code=303
        )

    request.state.user_id = _resolve_user(current_user(request))
    return await call_next(request)
