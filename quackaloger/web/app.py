"""FastAPI application factory."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from quackaloger import __version__
from quackaloger.config import get_settings

STATIC_DIR = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    from quackaloger import db
    from quackaloger.core.background import background
    from quackaloger.core.jobs import runner

    settings = get_settings()
    logging.basicConfig(level=settings.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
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
        return JSONResponse({"ok": True, "version": __version__})

    return app
