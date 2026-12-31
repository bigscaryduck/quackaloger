from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlmodel import Session, select

from quackaloger.core.jobs import runner
from quackaloger.db import get_session
from quackaloger.models import Job
from quackaloger.web import views
from quackaloger.web.ui import is_htmx, redirect, render, toast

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


@router.post("/jobs/{job_id}/stop")
def stop_job(request: Request, job_id: int):
    msg = "Stopping." if runner.cancel(job_id) else "That job has already finished."
    if is_htmx(request):
        return toast(HTMLResponse(""), msg, jobs_started=True)
    return redirect("/activity", msg)


@router.get("/jobs/{job_id}")
def job_detail(request: Request, job_id: int, session: Session = Depends(get_session)):
    return render(request, "partials/job_log.html", {"job": session.get(Job, job_id)})
