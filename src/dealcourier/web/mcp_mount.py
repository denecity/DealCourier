"""Mount the MCP hunt tools inside the dashboard app, one URL per user.

Why in this app rather than a server of its own: the dashboard is already
published (a Cloudflare tunnel points the public hostname at 127.0.0.1:8000),
so riding that gives Claude a remote connector with no second tunnel, no second
port and no extra process to keep alive.

The URL is ``https://<host>/mcp/<token>``, and the token is the whole
authentication story: Claude's connector dialog takes a URL and nothing else.
Each user has their own (issued from the user badge in the dashboard), only
its hash is stored, and it decides whose hunts the tools see. An unknown token
gets a 404, the same as a path that does not exist.
"""

import contextlib
import logging

from fastapi import FastAPI
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import PlainTextResponse

from dealcourier.config import get_config
from dealcourier.mcp_server import USER_SCOPE_KEY, mcp
from dealcourier.users import user_id_for_mcp_token

logger = logging.getLogger("dealcourier.web.mcp")

# The sub-app's one route. Every token is rewritten onto it once the token has
# been checked, so the SDK never sees, logs or echoes a credential.
ENDPOINT = "/endpoint"

_mounted = False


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


class _TokenGate:
    """ASGI wrapper: `/<token>` → the user it belongs to, or 404."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        root = scope.get("root_path", "")
        rest = scope["path"][len(root):] if scope["path"].startswith(root) else scope["path"]
        token = rest.strip("/")
        user_id = user_id_for_mcp_token(token) if "/" not in token else None
        if user_id is None:
            return await PlainTextResponse("Not Found", 404)(scope, receive, send)
        scope = {**scope, "path": root + ENDPOINT, "raw_path": (root + ENDPOINT).encode(),
                 USER_SCOPE_KEY: user_id}
        await self.app(scope, receive, send)


def mount(app: FastAPI) -> None:
    """Mount the endpoint. Always: without a valid token it answers nothing."""
    global _mounted
    sub_app = mcp.streamable_http_app(
        streamable_http_path=ENDPOINT,
        transport_security=TransportSecuritySettings(
            allowed_hosts=_allowed_hosts(get_config()),
            allowed_origins=["*"],
        ),
    )
    app.mount("/mcp", _TokenGate(sub_app))
    _mounted = True
    logger.info("MCP endpoint mounted at /mcp/<user token>")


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
