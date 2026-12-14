from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlmodel import Session, select

from quackaloger.db import get_session
from quackaloger.models import Library, Source
from quackaloger.web import views
from quackaloger.web.ui import render

router = APIRouter()


@router.get("/")
def dashboard(request: Request, session: Session = Depends(get_session)):
    libs = session.exec(select(Library).order_by(Library.name)).all()
    sources = session.exec(select(Source).order_by(Source.name)).all()
    cards = [views.library_card(session, lib) for lib in libs]
    total_review = sum(c["counts"]["review"] for c in cards)
    total_problems = sum(c["counts"]["problems"] for c in cards)
    return render(request, "dashboard.html", {
        "cards": cards,
        "sources": sources,
        "total_review": total_review,
        "total_problems": total_problems,
        "events": views.recent_events(session, 10),
        "jobs": views.active_jobs(session),
        "page": "dashboard",
    }, session)
