"""FastAPI application setup."""

from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from dealcourier.web.routers import (
    analytics,
    dashboard,
    hunts,
    logs,
    prompts,
    scheduler,
    search_items,
    settings,
)

FRONTEND_DIR = Path(__file__).parent / "frontend"

app = FastAPI(title="DealCourier", version="2.0.0")

# Register API routers
app.include_router(dashboard.router, prefix="/api")
app.include_router(analytics.router, prefix="/api")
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


@app.get("/health")
async def health():
    return {"status": "ok"}
