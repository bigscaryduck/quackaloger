from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func
from sqlmodel import Session, select

from quackaloger.core import jobs, pipeline
from quackaloger.db import get_session
from quackaloger.models import Item, Library, Source
from quackaloger.web import views
from quackaloger.web.ui import redirect, render

router = APIRouter(prefix="/sources")


def _reload_watchers() -> None:
    from quackaloger.core.background import background

    if background.scheduler.running:
        background.reload()


@router.get("")
def list_sources(request: Request, session: Session = Depends(get_session)):
    rows = []
    scanning = {j.source_id for j in views.active_jobs(session)}
    for src in session.exec(select(Source).order_by(Source.name)).all():
        counts = dict(session.exec(select(Item.status, func.count()).where(Item.source_id == src.id)
                                   .group_by(Item.status)).all())
        libs = session.exec(select(Library).where(Library.source_id == src.id)).all()
        rows.append({"src": src, "counts": counts, "total": sum(counts.values()), "libs": libs,
                     "exists": Path(src.path).is_dir(), "scanning": src.id in scanning})
    return render(request, "sources.html", {"rows": rows, "page": "sources"}, session)


@router.post("")
async def create_source(request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    path = (form.get("path") or "").strip().rstrip("/")
    if not path or not Path(path).is_dir():
        return redirect("/sources", f"{path or 'That'} is not a folder the container can see.", "error")
    if session.exec(select(Source).where(Source.path == path)).first():
        return redirect("/sources", "That folder is already a source.", "warn")
    src = Source(name=(form.get("name") or Path(path).name).strip(), path=path,
                 vertical=form.get("vertical", "audiobooks"))
    session.add(src)
    session.commit()
    jobs.submit_source_scan(src.id, "First scan")
    _reload_watchers()
    return redirect("/sources", f"Added {src.name}. Scanning now.")


@router.post("/{source_id}")
async def update_source(request: Request, source_id: int, session: Session = Depends(get_session)):
    src = session.get(Source, source_id)
    if not src:
        raise HTTPException(404)
    form = await request.form()
    src.name = (form.get("name") or src.name).strip()
    src.watch = form.get("watch") == "on"
    try:
        src.scan_interval_minutes = max(0, int(form.get("scan_interval_minutes") or 60))
    except ValueError:
        pass
    session.add(src)
    session.commit()
    _reload_watchers()
    return redirect("/sources", f"Saved {src.name}.")


@router.post("/{source_id}/scan")
def scan(request: Request, source_id: int, session: Session = Depends(get_session)):
    src = session.get(Source, source_id)
    if not src:
        raise HTTPException(404)
    jobs.submit_source_scan(src.id, "Manual scan")
    return redirect(request.headers.get("referer") or "/sources", f"Scanning {src.name}.")


@router.post("/{source_id}/stop")
def stop(source_id: int, session: Session = Depends(get_session)):
    src = session.get(Source, source_id)
    if not src:
        raise HTTPException(404)
    if not jobs.runner.cancel_source(source_id):
        return redirect("/sources", f"Nothing is running for {src.name}.")
    return redirect("/sources", f"Stopping the scan of {src.name}.")


@router.post("/{source_id}/delete")
def delete(source_id: int, session: Session = Depends(get_session)):
    src = session.get(Source, source_id)
    if not src:
        raise HTTPException(404)
    if session.exec(select(Library).where(Library.source_id == src.id)).first():
        return redirect("/sources", "Delete the libraries that use this folder first.", "warn")
    with jobs.runner.hold_source(source_id) as idle:
        if not idle:
            return redirect("/sources", f"The scan of {src.name} is still stopping. "
                                        "Press Remove again in a moment.", "warn")
        pipeline.delete_source(session, src)
    _reload_watchers()
    return redirect("/sources", f"Removed {src.name}. Nothing on disk was touched.")
