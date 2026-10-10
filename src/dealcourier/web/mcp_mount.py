"""Mount the MCP hunt tools inside the dashboard app, behind a secret path.

Why in this app rather than a server of its own: the dashboard is already
published (a Cloudflare tunnel points the public hostname at 127.0.0.1:8000),
so riding that gives Claude a remote connector with no second tunnel, no second
port and no extra process to keep alive.

The secret path segment is the whole authentication story. Nothing else in this
app authenticates anything, so treat `mcp_secret` as a password: it is in
SECRET_KEYS, it never leaves via the settings API, and when it is unset the
endpoint is not mounted at all rather than mounted openly.

The final URL is ``https://<host>/mcp/<mcp_secret>`` -- the sub-app serves at
its own root so the secret is the last segment, which is the string pasted into
the connector dialog.
"""

import contextlib
import logging
import secrets

from fastapi import FastAPI
from mcp.server.transport_security import TransportSecuritySettings

from dealcourier.config import get_config
from dealcourier.mcp_server import mcp

logger = logging.getLogger("dealcourier.web.mcp")

# Set by mount(), read by lifespan(). The session manager may only be started
# once streamable_http_app() has built it, and only if we actually mounted.
_mounted = False


def new_secret() -> str:
    """A fresh URL-safe path secret. 32 bytes: it is guessing that must fail."""
    return secrets.token_urlsafe(32)


def _allowed_hosts(cfg) -> list[str]:
    """Host headers to accept, including the public name behind the tunnel.

    The SDK's DNS-rebinding protection matches the Host header exactly, and
    cloudflared forwards the public hostname rather than localhost, so a
    tunnelled request fails until that name is listed. Both bare and
    port-suffixed forms are allowed because a browser sends the port and a
    proxy usually does not.
    """
    hosts = ["127.0.0.1", "localhost", f"127.0.0.1:{cfg.port}", f"localhost:{cfg.port}"]
    for name in (cfg.mcp_allowed_hosts or "").split(","):
        name = name.strip()
        if name:
            hosts += [name, f"{name}:443", f"{name}:{cfg.port}"]
    return hosts


def mount(app: FastAPI) -> str | None:
    """Mount the MCP endpoint if a secret is configured. Returns its path.

    Returns None when `mcp_secret` is empty, which is the default: an endpoint
    that can rewrite hunts should not appear on a public hostname because
    someone enabled a tunnel for the dashboard.
    """
    global _mounted

    cfg = get_config()
    secret = (cfg.mcp_secret or "").strip()
    if not secret:
        return None

    if "/" in secret or len(secret) < 16:
        # Cheap guard against a hand-typed "secret" that is neither secret nor
        # a valid single path segment.
        logger.error(
            "mcp_secret must be a single path segment of at least 16 characters; "
            "MCP endpoint not mounted"
        )
        return None

    path = f"/mcp/{secret}"
    # The secret is the sub-app's own route rather than part of the mount path,
    # so /mcp/<secret> matches exactly. Mounting at the full path instead makes
    # Starlette 307 to a trailing-slash variant, and a connector that does not
    # replay a POST across the redirect would simply fail to connect.
    sub_app = mcp.streamable_http_app(
        streamable_http_path=f"/{secret}",
        transport_security=TransportSecuritySettings(
            allowed_hosts=_allowed_hosts(cfg),
            allowed_origins=["*"],
        ),
    )
    app.mount("/mcp", sub_app)
    _mounted = True
    # The secret itself is never logged: this file is rendered verbatim in the
    # dashboard's Logs tab, which is reachable by anyone who can reach the app.
    logger.info("MCP endpoint mounted at /mcp/<mcp_secret>")
    return path


@contextlib.asynccontextmanager
async def lifespan():
    """Run the streamable-HTTP session manager for the lifetime of the app.

    A mounted Starlette sub-app does not get its lifespan run by the parent, so
    without this every MCP request fails on a session manager that was never
    started.
    """
    if not _mounted:
        yield
        return
    async with mcp.session_manager.run():
        yield
