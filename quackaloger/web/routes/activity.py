from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlmodel import Session, select

from quackaloger.db import get_session
from quackaloger.models import Job
from quackaloger.web import views
from quackaloger.web.ui import render

router = APIRouter(prefix="/activity")


@router.get("")
def activity(request: Request, session: Session = Depends(get_session)):
    jobs = session.exec(select(Job).order_by(Job.id.desc()).limit(30)).all()
    return render(request, "activity.html", {"jobs": jobs, "events": views.recent_events(session, 100),
                                             "page": "activity"}, session)


@router.get("/live")
def live(request: Request, session: Session = Depends(get_session)):
    """Polled by the job bar in the page header."""
    return render(request, "partials/jobbar.html", {"active_jobs": views.active_jobs(session),
                                                        "last_job_done": views.last_finished_job(session)})


@router.get("/jobs/{job_id}")
def job_detail(request: Request, job_id: int, session: Session = Depends(get_session)):
    return render(request, "partials/job_log.html", {"job": session.get(Job, job_id)})
