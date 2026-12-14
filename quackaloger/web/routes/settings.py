from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlmodel import Session

from quackaloger.config import get_settings
from quackaloger.core import prefs as prefs_mod
from quackaloger.db import get_session
from quackaloger.verticals.audiobooks.providers import AUDIBLE_TLDS
from quackaloger.web.ui import redirect, render

router = APIRouter(prefix="/settings")

REGION_LABELS = {"us": "United States", "uk": "United Kingdom", "ca": "Canada", "au": "Australia",
                 "de": "Germany", "fr": "France", "it": "Italy", "es": "Spain", "in": "India", "jp": "Japan"}


@router.get("")
def settings_page(request: Request, session: Session = Depends(get_session)):
    return render(request, "settings.html", {
        "prefs": prefs_mod.get_all(session), "regions": [(k, REGION_LABELS[k]) for k in AUDIBLE_TLDS],
        "settings": get_settings(), "page": "settings",
    }, session)


@router.post("")
async def save(request: Request, session: Session = Depends(get_session)):
    form = await request.form()

    def num(name: str, default: float, lo: float, hi: float) -> float:
        try:
            return max(lo, min(hi, float(form.get(name, default))))
        except ValueError:
            return default

    prefs_mod.set_many(session, {
        "audible_region": form.get("audible_region", "us") if form.get("audible_region") in AUDIBLE_TLDS else "us",
        "use_audnexus": form.get("use_audnexus") == "on",
        "request_delay": num("request_delay", 0.4, 0.0, 10.0),
        "settle_seconds": int(num("settle_seconds", 120, 0, 3600)),
        "min_match_score": num("min_match_score", 50, 10, 100) / 100.0,
        "watch_debounce_seconds": int(num("watch_debounce_seconds", 20, 2, 600)),
    })
    return redirect("/settings", "Settings saved.")
