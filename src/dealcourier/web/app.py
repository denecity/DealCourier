"""FastAPI application setup."""

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from starlette.middleware.sessions import SessionMiddleware

from dealcourier.web import auth, mcp_mount
from dealcourier.web.routers import hunts, logs, prompts, scheduler, search_items, settings

FRONTEND_DIR = Path(__file__).parent / "frontend"

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Hold open whatever the mounted sub-apps need for the process lifetime.

    Only the MCP endpoint needs anything today; see `mcp_mount`.
    """
    async with mcp_mount.lifespan():
        yield


app = FastAPI(title="DealCourier", version="3.0.0", lifespan=lifespan)

# Sign-in, and the gate in front of everything else.
#
# Order matters and is the reverse of how it reads: add_middleware puts each
# new layer OUTSIDE the previous one, so SessionMiddleware must be added last
# to wrap the auth middleware -- otherwise request.session does not exist yet
# when the gate looks for a signed-in address.
app.middleware("http")(auth.auth_middleware)
app.add_middleware(SessionMiddleware, **auth.session_settings())
app.include_router(auth.router)

# Register API routers
app.include_router(hunts.router, prefix="/api")
app.include_router(search_items.router, prefix="/api")
app.include_router(settings.router, prefix="/api")
app.include_router(scheduler.router, prefix="/api")
app.include_router(prompts.router, prefix="/api")
app.include_router(logs.router, prefix="/api")

# Serve static files (CSS, JS). Mounted unconditionally: the dashboard loads
# its stylesheets and scripts from here, so a missing directory should fail
# loudly at startup rather than serving an unstyled, non-functional page.
static_dir = FRONTEND_DIR / "static"
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

# The MCP endpoint for Claude, at /mcp/<user token>.
# Must happen at import time: the lifespan above starts its session manager,
# and that only exists once the sub-app has been built.
mcp_mount.mount(app)


def static_version() -> str:
    """A token that changes whenever any CSS or JS file changes.

    Appended to every static URL so the browser refetches after an update.
    Without it the browser happily serves a cached stylesheet against new
    markup, which looks exactly like broken CSS: an update shipped once where
    the cards were styled from the old file and the new controls were not.

    Recomputed per request rather than cached at import, so editing a file
    during development takes effect on reload without restarting the app.
    """
    newest = 0.0
    for path in static_dir.rglob("*"):
        if path.suffix in (".css", ".js"):
            newest = max(newest, path.stat().st_mtime)
    return str(int(newest))


@app.get("/")
async def index():
    """Serve the dashboard HTML."""
    index_file = FRONTEND_DIR / "templates" / "index.html"
    if index_file.exists():
        from fastapi.responses import HTMLResponse

        html = index_file.read_text(encoding="utf-8")
        html = html.replace("__STATIC_VERSION__", static_version())
        return HTMLResponse(html)
    return {"message": "DealCourier API is running. Frontend not found."}


@app.get("/manifest.webmanifest")
async def manifest():
    """What a phone needs to install the dashboard as an app (D16)."""
    from fastapi.responses import JSONResponse

    return JSONResponse({
        "name": "DealCourier", "short_name": "DealCourier", "start_url": "/", "scope": "/",
        "display": "standalone", "background_color": "#0e0d14", "theme_color": "#131220",
        "icons": [
            {"src": "/static/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"},
            {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/static/icon-maskable.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }, media_type="application/manifest+json")


@app.get("/sw.js")
async def service_worker():
    """Shows alerts and opens them (notifications/push). Served from the root,
    not /static: a service worker only reaches pages under its own path."""
    from fastapi.responses import FileResponse

    # no-cache: the browser asks again on every check, so a change reaches
    # phones the next time the app is opened.
    return FileResponse(static_dir / "sw.js", media_type="text/javascript",
                        headers={"Cache-Control": "no-cache"})


@app.get("/health")
async def health():
    return {"status": "ok"}
