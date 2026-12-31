"""Template rendering, flash messages and small view helpers shared by routes."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import func
from sqlmodel import Session, select

from quackaloger import COMMIT, __version__, build_info
from quackaloger.core.verticals import all_verticals, get_vertical
from quackaloger.models import EntryState, Item, ItemStatus, Job, Library, LibraryEntry, Source, SyncState

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
FLASH_COOKIE = "quack_flash"


def _ago(value: datetime | None) -> str:
    if not value:
        return "never"
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    secs = int((datetime.now(UTC) - value).total_seconds())
    if secs < 45:
        return "just now"
    if secs < 3600:
        return f"{secs // 60} min ago"
    if secs < 86400:
        return f"{secs // 3600} h ago"
    days = secs // 86400
    return f"{days} day{'s' if days != 1 else ''} ago"


def _duration(seconds: float | int | None) -> str:
    seconds = int(seconds or 0)
    if seconds <= 0:
        return ""
    h, m = divmod(seconds // 60, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m {seconds % 60:02d}s"


def _size(n: int | None) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def _pct(v: float | None) -> int:
    return int(round((v or 0) * 100))


def _conf_class(v: float | None) -> str:
    v = v or 0
    if v >= 0.9:
        return "hi"
    if v >= 0.7:
        return "mid"
    return "lo"


LINK_LABELS = {"hardlink": "Hard links", "symlink": "Symlinks", "copy": "Copies"}
PROVIDER_LABELS = {"comicvine": "ComicVine", "audible": "Audible", "audnexus": "Audnexus", "metron": "Metron"}


def _provider(v: Any) -> str:
    v = str(v or "")
    return PROVIDER_LABELS.get(v.lower(), v[:1].upper() + v[1:])


TEMPLATES.env.filters.update(link_label=lambda m: LINK_LABELS.get(str(getattr(m, "value", m)), str(m)), ago=_ago, duration=_duration, size=_size, pct=_pct, conf=_conf_class,
                             tojson_attr=lambda v: json.dumps(v), provider=_provider)
TEMPLATES.env.globals.update(version=__version__, build=build_info(), asset_v=COMMIT or __version__, ItemStatus=ItemStatus, EntryState=EntryState, SyncState=SyncState)


def nav_context(session: Session) -> dict[str, Any]:
    """Sidebar data: every library with its pending count."""
    libs = session.exec(select(Library).order_by(Library.name)).all()
    pending = dict(session.exec(
        select(LibraryEntry.library_id, func.count())
        .join(Item, Item.id == LibraryEntry.item_id)
        .where(LibraryEntry.state == EntryState.PENDING,
               Item.status.not_in([ItemStatus.WAITING, ItemStatus.MISSING, ItemStatus.NEW]))
        .group_by(LibraryEntry.library_id)
    ).all())
    errors = dict(session.exec(
        select(LibraryEntry.library_id, func.count()).where(LibraryEntry.sync_state == SyncState.ERROR)
        .group_by(LibraryEntry.library_id)
    ).all())
    return {
        "nav_libraries": [{"lib": lib, "pending": pending.get(lib.id, 0), "errors": errors.get(lib.id, 0),
                           "preset_label": get_vertical(lib.vertical).preset(lib.preset).label} for lib in libs],
        "nav_sources": session.exec(select(Source).order_by(Source.name)).all(),
        "verticals": all_verticals(),
        "active_jobs": list(session.exec(select(Job).where(Job.status.in_(["queued", "running"]))
                                         .order_by(Job.id)).all()),
        "last_job_done": session.exec(select(func.max(Job.id)).where(Job.status.in_(["done", "failed", "cancelled"]))).one() or 0,
    }


def render(request: Request, template: str, ctx: dict[str, Any], session: Session | None = None,
           status_code: int = 200) -> HTMLResponse:
    data = {"request": request, **ctx}
    if session is not None and not request.headers.get("HX-Request"):
        data.update(nav_context(session))
    if session is not None and "ai_ready" not in data:
        from quackaloger import ai
        from quackaloger.core import prefs as prefs_mod

        data["ai_ready"] = ai.configured(prefs_mod.get_all(session))
    flash = request.cookies.get(FLASH_COOKIE)
    if flash and "flash" not in data:
        try:
            data["flash"] = json.loads(unquote(flash))
        except ValueError:
            data["flash"] = None
    resp = TEMPLATES.TemplateResponse(request, template, data, status_code=status_code)
    if flash:
        resp.delete_cookie(FLASH_COOKIE)
    return resp


def redirect(url: str, message: str | None = None, kind: str = "ok") -> RedirectResponse:
    resp = RedirectResponse(url, status_code=303)
    if message:
        resp.set_cookie(FLASH_COOKIE, quote(json.dumps({"message": message, "kind": kind})), max_age=30)
    return resp


def toast(resp: Response, message: str, kind: str = "ok", jobs_started: bool = False) -> Response:
    """Attach a toast to an HTMX response. ``jobs_started`` makes the job bar poll now."""
    events: dict[str, Any] = {"toast": {"message": message, "kind": kind}}
    if jobs_started:
        events["jobs-started"] = True
    resp.headers["HX-Trigger"] = json.dumps(events)
    return resp


def is_htmx(request: Request) -> bool:
    return bool(request.headers.get("HX-Request"))
