from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlmodel import Session
from starlette.concurrency import run_in_threadpool

from quackaloger import ai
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
    import os

    from quackaloger.verticals.comics.providers import BUDGET

    prefs = prefs_mod.get_all(session)
    key, source = ai.api_key(prefs)
    return render(request, "settings.html", {
        "prefs": prefs, "regions": [(k, REGION_LABELS[k]) for k in AUDIBLE_TLDS],
        "settings": get_settings(), "page": "settings",
        "cv_key_set": bool(prefs.get("comicvine_api_key")), "cv_key_env": bool(os.environ.get("QUACK_COMICVINE_API_KEY")),
        "cv_budget": BUDGET.status(),
        "ai_providers": list(ai.PROVIDERS.values()), "ai_spec": ai.spec(prefs),
        "ai_key_source": source, "ai_key_mask": ai.mask(key) if key else "", "ai_used_today": ai.used_today(prefs),
    }, session)


@router.post("")
async def save(request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    _save(session, form)
    return redirect("/settings", "Settings saved.")


@router.post("/ai-test")
async def ai_test(request: Request, session: Session = Depends(get_session)):
    """Save the form, then make one small AI call so the user knows the key works."""
    from quackaloger.verticals.audiobooks import AI_SYSTEM, AudiobookGuess

    _save(session, await request.form())
    prefs = prefs_mod.get_all(session)
    provider = ai.get_provider(prefs)
    if provider is None:
        return redirect("/settings#ai", "Add an API key first.", "warn")
    sample = ('Identify this audiobook.\n\n{"folder": "Sanderson - Mistborn 01 - The Final Empire (Kramer)", '
              '"files": [{"file": "The Final Empire.m4b", "length": "24h39m"}]}')
    try:
        guess = await run_in_threadpool(provider.extract, AI_SYSTEM, sample, AudiobookGuess)
    except ai.AIError as exc:
        return redirect("/settings#ai", f"AI test failed: {exc}", "warn")
    what = f"{guess.title} by {', '.join(guess.authors) or '?'}"
    if guess.series:
        what += f" ({guess.series}, Book {guess.sequence or '?'})"
    return redirect("/settings#ai", f"The AI helper works. {provider.model} read the sample as {what}.")


def _save(session: Session, form) -> None:
    def num(name: str, default: float, lo: float, hi: float) -> float:
        try:
            return max(lo, min(hi, float(form.get(name, default))))
        except ValueError:
            return default

    cv_key = (form.get("comicvine_api_key") or "").strip()
    if form.get("clear_comicvine_api_key") == "on":
        prefs_mod.set_many(session, {"comicvine_api_key": ""})
    elif cv_key:
        prefs_mod.set_many(session, {"comicvine_api_key": cv_key})
    current = prefs_mod.get_all(session)
    provider = form.get("ai_provider") if form.get("ai_provider") in ai.PROVIDERS else "claude"
    models = {m.id for m in ai.PROVIDERS[provider].models}
    key = str(form.get("ai_api_key") or "").strip()
    if form.get("ai_forget_key") == "on":
        key = ""
    elif not key:
        key = current.get("ai_api_key", "")
    prefs_mod.set_many(session, {
        "ai_enabled": form.get("ai_enabled") == "on",
        "ai_provider": provider,
        "ai_api_key": key,
        "ai_model": form.get("ai_model") if form.get("ai_model") in models else ai.PROVIDERS[provider].default_model,
        "ai_threshold": num("ai_threshold", 75, 10, 100) / 100.0,
        "ai_daily_limit": int(num("ai_daily_limit", 200, 0, 100000)),
        "audible_region": form.get("audible_region", "us") if form.get("audible_region") in AUDIBLE_TLDS else "us",
        "use_audnexus": form.get("use_audnexus") == "on",
        "request_delay": num("request_delay", 0.4, 0.0, 10.0),
        "settle_seconds": int(num("settle_seconds", 120, 0, 3600)),
        "min_match_score": num("min_match_score", 50, 10, 100) / 100.0,
        "watch_debounce_seconds": int(num("watch_debounce_seconds", 20, 2, 600)),
    })
