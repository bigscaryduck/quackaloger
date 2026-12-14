"""FastAPI application factory."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from quackaloger import __version__, build_info
from quackaloger.config import get_settings

STATIC_DIR = Path(__file__).parent / "static"


#: Requests the UI or Docker make on a timer. Logging them buries real activity.
QUIET_PATHS = ("/healthz", "/activity/live")


class _QuietAccessFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        path = args[2] if isinstance(args, tuple) and len(args) >= 3 else ""
        return not (isinstance(path, str) and path.split("?")[0] in QUIET_PATHS)


def _quiet_logs(level: str) -> None:
    """Keep INFO logs about Quackaloger's own work, not its plumbing."""
    if level == "DEBUG":
        return
    for name in ("apscheduler", "alembic", "watchfiles", "httpx"):
        logging.getLogger(name).setLevel(logging.WARNING)
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _QuietAccessFilter) for f in access.filters):
        access.addFilter(_QuietAccessFilter())


@asynccontextmanager
async def lifespan(app: FastAPI):
    from quackaloger import db
    from quackaloger.core.background import background
    from quackaloger.core.jobs import runner

    settings = get_settings()
    logging.basicConfig(level=settings.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    _quiet_logs(settings.log_level.upper())
    db.migrate()
    runner.start()
    if settings.background:
        background.start()
    try:
        yield
    finally:
        if settings.background:
            background.shutdown()
        runner.stop()


def create_app() -> FastAPI:
    from quackaloger.web.routes import activity, api, dashboard, items, libraries, sources
    from quackaloger.web.routes import settings as settings_routes

    app = FastAPI(title="Quackaloger", version=__version__, lifespan=lifespan, docs_url="/api/docs", redoc_url=None)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    for module in (dashboard, libraries, items, sources, activity, settings_routes, api):
        app.include_router(module.router)

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> JSONResponse:
        b = build_info()
        return JSONResponse({"ok": True, "version": __version__, "commit": b["commit"], "built": b["built"]})

    @app.get("/version", include_in_schema=False)
    def version() -> JSONResponse:
        return JSONResponse(build_info())

    return app
