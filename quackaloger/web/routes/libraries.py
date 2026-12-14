from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlmodel import Session, select

from quackaloger.core import jobs, linker, naming, pipeline, projector
from quackaloger.core.verticals import all_verticals, get_vertical
from quackaloger.db import get_session
from quackaloger.models import ApprovalMode, EntryState, Item, Library, LibraryEntry, LinkMode, Source
from quackaloger.web import views
from quackaloger.web.ui import is_htmx, redirect, render, toast

router = APIRouter(prefix="/libraries")


def _comicvine_ready(session: Session) -> bool:
    import os

    from quackaloger.core import prefs as prefs_mod

    return bool(prefs_mod.get_all(session).get("comicvine_api_key") or os.environ.get("QUACK_COMICVINE_API_KEY"))


def _lib(session: Session, lib_id: int) -> Library:
    lib = session.get(Library, lib_id)
    if not lib:
        raise HTTPException(404, "Library not found")
    return lib


def _form_ctx(session: Session, lib: Library | None, vertical_id: str = "audiobooks", errors: dict | None = None,
              values: dict | None = None) -> dict:
    vertical = get_vertical(lib.vertical if lib else vertical_id)
    presets = vertical.presets()
    sources = session.exec(select(Source).where(Source.vertical == vertical.id).order_by(Source.name)).all()
    v = values or {}
    if lib:
        v = {"name": lib.name, "source_id": lib.source_id, "preset": lib.preset, "output_path": lib.output_path,
             "link_mode": lib.link_mode, "approval_mode": lib.approval_mode,
             "auto_threshold": int(lib.auto_threshold * 100), **(lib.options or {}), **v}
    else:
        preset = vertical.preset(v.get("preset", presets[0].id))
        v = {"preset": preset.id, "link_mode": LinkMode.HARDLINK, "approval_mode": ApprovalMode.AUTO,
             "auto_threshold": 90, "source_id": sources[0].id if sources else "", **preset.defaults, **v}
    return {"lib": lib, "vertical": vertical, "presets": presets, "sources": sources, "v": v,
            "errors": errors or {}, "sample": vertical.sample_meta(), "tokens": presets[0].tokens,
            "verticals": all_verticals()}


@router.get("/new")
def new_library(request: Request, vertical: str = "audiobooks", preset: str = "",
                session: Session = Depends(get_session)):
    values = {"preset": preset} if preset else {}
    return render(request, "library_form.html", {**_form_ctx(session, None, vertical, values=values),
                                                 "page": "new-library"}, session)


def _parse_form(session: Session, form, lib: Library | None) -> tuple[dict, dict]:
    vertical = get_vertical(lib.vertical if lib else form.get("vertical", "audiobooks"))
    errors: dict[str, str] = {}
    v = {k: (form.get(k) or "").strip() for k in
         ("name", "source_id", "new_source_path", "preset", "output_path", "link_mode", "approval_mode",
          "auto_threshold", "pattern", "on_source_removed")}
    v["vertical_options"] = vertical.parse_options(form)
    v.update(v["vertical_options"])

    if not v["name"]:
        errors["name"] = "Give the library a name, like “Audiobookshelf”."
    if not v["source_id"] and not v["new_source_path"]:
        errors["source"] = "Pick the folder your downloads land in."
    if v["new_source_path"] and not Path(v["new_source_path"]).is_dir():
        errors["source"] = f"{v['new_source_path']} is not a folder the container can see."
    if not v["output_path"]:
        errors["output_path"] = "Pick where the organized library should be created."
    elif not v["output_path"].startswith("/"):
        errors["output_path"] = "Use an absolute path, like /data/media/audiobooks_abs."
    preset = vertical.preset(v["preset"])
    v["pattern"] = v["pattern"] or preset.defaults.get("pattern", "")
    err = naming.validate(v["pattern"], preset.tokens)
    if err:
        errors["pattern"] = err
    errors.update(vertical.validate_options(v["vertical_options"], preset))
    v.update(v["vertical_options"])
    if v["link_mode"] not in {m.value for m in LinkMode}:
        v["link_mode"] = LinkMode.HARDLINK
    if v["approval_mode"] not in {m.value for m in ApprovalMode}:
        v["approval_mode"] = ApprovalMode.MANUAL
    try:
        v["auto_threshold"] = max(50, min(100, int(v["auto_threshold"] or 90)))
    except ValueError:
        v["auto_threshold"] = 90
    return v, errors


def _apply(session: Session, lib: Library, v: dict) -> None:
    vertical = get_vertical(lib.vertical)
    lib.name = v["name"]
    lib.preset = v["preset"]
    lib.output_path = v["output_path"].rstrip("/") or v["output_path"]
    lib.link_mode = v["link_mode"]
    lib.approval_mode = v["approval_mode"]
    lib.auto_threshold = v["auto_threshold"] / 100.0
    opts = dict(vertical.preset(v["preset"]).defaults)
    opts.update(v["vertical_options"])
    opts.update({"pattern": v["pattern"], "on_source_removed": v["on_source_removed"] or "keep"})
    # UI state (dismissed hints) isn't on the form; keep it across saves.
    opts.update({k: val for k, val in (lib.options or {}).items() if k.startswith("ui_")})
    lib.options = opts


def _source_for(session: Session, v: dict, vertical_id: str) -> Source:
    if v["new_source_path"]:
        path = v["new_source_path"].rstrip("/")
        existing = session.exec(select(Source).where(Source.path == path)).first()
        if existing:
            return existing
        src = Source(name=Path(path).name or path, path=path, vertical=vertical_id)
        session.add(src)
        session.flush()
        return src
    return session.get(Source, int(v["source_id"]))


@router.post("")
async def create_library(request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    v, errors = _parse_form(session, form, None)
    vertical_id = form.get("vertical", "audiobooks")
    if errors:
        return render(request, "library_form.html", {**_form_ctx(session, None, vertical_id, errors, v),
                                                     "page": "new-library"}, session, status_code=422)
    source = _source_for(session, v, vertical_id)
    lib = Library(name=v["name"], source_id=source.id, vertical=vertical_id, output_path=v["output_path"])
    _apply(session, lib, v)
    pf = linker.preflight(source.path, lib.output_path, lib.link_mode)
    lib.preflight_ok, lib.preflight_message = pf.ok, pf.message
    session.add(lib)
    session.commit()
    jobs.submit_source_scan(source.id, "First scan")
    from quackaloger.core.background import background

    background.reload() if background.scheduler.running else None
    return redirect(f"/libraries/{lib.id}", f"{lib.name} created. Scanning {source.path} now.")


@router.get("/{lib_id}")
def view_library(request: Request, lib_id: int, tab: str = "", q: str = "", page: int = 1,
                 session: Session = Depends(get_session)):
    lib = _lib(session, lib_id)
    counts = views.tab_counts(session, lib)
    if not tab:
        tab = "review" if counts["review"] else "library"
    page = max(1, page)
    per_page = 60
    rows, total = views.library_rows(session, lib, tab, q, per_page, (page - 1) * per_page)
    ctx = {"lib": lib, "tab": tab, "tabs": views.TABS, "counts": counts, "rows": rows, "total": total,
           "q": q, "page": page, "pages": max(1, -(-total // per_page)),
           "source": session.get(Source, lib.source_id), "vertical": get_vertical(lib.vertical),
           "preset": get_vertical(lib.vertical).preset(lib.preset),
           "jobs": views.active_jobs(session), "nav_active": lib.id, "page_name": "library",
           "comicvine_ready": _comicvine_ready(session)}
    if is_htmx(request) and request.headers.get("HX-Target") == "item-list":
        return render(request, "partials/library_list.html", ctx, session)
    return render(request, "library.html", ctx, session)


@router.get("/{lib_id}/settings")
def edit_library(request: Request, lib_id: int, session: Session = Depends(get_session)):
    lib = _lib(session, lib_id)
    return render(request, "library_form.html", {**_form_ctx(session, lib), "nav_active": lib.id}, session)


@router.post("/{lib_id}/settings")
async def update_library(request: Request, lib_id: int, session: Session = Depends(get_session)):
    lib = _lib(session, lib_id)
    form = await request.form()
    v, errors = _parse_form(session, form, lib)
    v["source_id"] = str(lib.source_id)
    errors.pop("source", None)
    if errors:
        return render(request, "library_form.html", {**_form_ctx(session, lib, errors=errors, values=v),
                                                     "nav_active": lib.id}, session, status_code=422)
    old_output = lib.output_path
    if old_output != v["output_path"].rstrip("/"):
        projector.remove_library_files(session, lib)
    _apply(session, lib, v)
    source = session.get(Source, lib.source_id)
    pf = linker.preflight(source.path, lib.output_path, lib.link_mode)
    lib.preflight_ok, lib.preflight_message = pf.ok, pf.message
    session.add(lib)
    session.commit()
    jobs.submit_library_sync(lib.id, "Settings changed")
    return redirect(f"/libraries/{lib.id}", "Saved. Re-syncing the library with the new settings.")


@router.post("/{lib_id}/delete")
def delete_library(lib_id: int, remove_files: str = Form(""), session: Session = Depends(get_session)):
    lib = _lib(session, lib_id)
    removed = projector.remove_library_files(session, lib) if remove_files == "on" else 0
    for e in session.exec(select(LibraryEntry).where(LibraryEntry.library_id == lib.id)).all():
        session.delete(e)
    from quackaloger.models import LinkRecord

    for r in session.exec(select(LinkRecord).where(LinkRecord.library_id == lib.id)).all():
        session.delete(r)
    name = lib.name
    session.delete(lib)
    session.commit()
    msg = f"Deleted {name}." + (f" Removed {removed} linked files; your downloads were not touched." if remove_files == "on" else
                                " The library folder was left as it is.")
    return redirect("/", msg)


@router.post("/{lib_id}/hide-tip")
def hide_tip(lib_id: int, session: Session = Depends(get_session)):
    """Remember that the user is done with this library's setup hint."""
    lib = _lib(session, lib_id)
    lib.options = {**(lib.options or {}), "ui_tip_hidden": True}
    session.add(lib)
    session.commit()
    return redirect(f"/libraries/{lib.id}", "Hint hidden. It's also in the README if you need it again.")


@router.post("/{lib_id}/sync")
def sync_library(request: Request, lib_id: int, session: Session = Depends(get_session)):
    lib = _lib(session, lib_id)
    jobs.submit_library_sync(lib.id, "Manual sync")
    return redirect(f"/libraries/{lib.id}", f"Syncing {lib.name}.")


@router.post("/{lib_id}/scan")
def scan_library_source(lib_id: int, session: Session = Depends(get_session)):
    lib = _lib(session, lib_id)
    jobs.submit_source_scan(lib.source_id, "Manual scan")
    return redirect(f"/libraries/{lib.id}", "Scanning for new downloads.")


@router.post("/{lib_id}/bulk")
async def bulk(request: Request, lib_id: int, session: Session = Depends(get_session)):
    lib = _lib(session, lib_id)
    form = await request.form()
    action = form.get("action", "")
    ids = [int(i) for i in form.getlist("item_ids") if str(i).isdigit()]
    if form.get("all_in_tab") == "1":
        rows, _ = views.library_rows(session, lib, form.get("tab", "review"), form.get("q", ""), limit=5000)
        ids = [r.item.id for r in rows]
    series = form.get("series_approve") or form.get("series_ignore")
    if series and str(series).isdigit():
        # A whole series from its group header: every item of it in this tab.
        action = "approve" if form.get("series_approve") else "ignore"
        rows, _ = views.library_rows(session, lib, form.get("tab", "review"), "", limit=5000)
        ids = [r.item.id for r in rows if r.item.collection_id == int(series)]
    if action == "reidentify" and ids:
        # Books you confirmed by hand keep their match; everything else is looked up again.
        jobs.submit_identify(ids, f"Look up {len(ids)} again in {lib.name}")
        return redirect(f"/libraries/{lib.id}?tab={form.get('tab', '')}&q={form.get('q', '')}",
                        f"Looking up {len(ids)} again. The list updates when it's done.")
    if action == "ask_ai" and ids:
        from quackaloger import ai
        from quackaloger.core import prefs as prefs_mod

        if not ai.configured(prefs_mod.get_all(session)):
            return redirect("/settings#ai", "Add an AI API key in Settings first.", "warn")
        jobs.submit_ask_ai(ids, f"Ask AI about {len(ids)} in {lib.name}")
        return redirect(f"/libraries/{lib.id}?tab={form.get('tab', '')}&q={form.get('q', '')}",
                        f"Asking the AI helper about {len(ids)}. The list updates when it's done.")
    state = {"approve": EntryState.APPROVED, "ignore": EntryState.IGNORED, "pending": EntryState.PENDING}.get(action)
    if not state or not ids:
        return redirect(f"/libraries/{lib.id}", "Select at least one item first.", "warn")
    n = 0
    for iid in ids:
        item = session.get(Item, iid)
        if item and item.source_id == lib.source_id:
            pipeline.decide(session, item, state, [lib.id])
            n += 1
    verb = {"approve": "Added", "ignore": "Ignored", "pending": "Moved back to review"}[action]
    noun = get_vertical(lib.vertical).item_noun_plural if n != 1 else get_vertical(lib.vertical).item_noun
    return redirect(f"/libraries/{lib.id}?tab={form.get('tab', '')}&q={form.get('q', '')}",
                    f"{verb} {n} {noun}" + (f" in {lib.name}." if action == "approve" else "."))


@router.post("/{lib_id}/items/{item_id}/{action}")
def row_action(request: Request, lib_id: int, item_id: int, action: str, session: Session = Depends(get_session)):
    """One-click approve / ignore from a list row (HTMX swaps the row out)."""
    lib = _lib(session, lib_id)
    item = session.get(Item, item_id)
    if item and action == "reidentify":
        jobs.submit_identify([item.id], f"Look up “{item.title}” again")
        msg = f"Looking up “{item.title}” again"
        if is_htmx(request):
            from fastapi.responses import HTMLResponse

            return toast(HTMLResponse(""), msg, jobs_started=True)
        return redirect(f"/libraries/{lib.id}", msg)
    state = {"approve": EntryState.APPROVED, "ignore": EntryState.IGNORED, "pending": EntryState.PENDING}.get(action)
    if not item or not state:
        raise HTTPException(404)
    pipeline.decide(session, item, state, [lib.id])
    msg = {"approve": f"Added “{item.title}” to {lib.name}", "ignore": f"Ignored “{item.title}”",
           "pending": f"“{item.title}” is back in review"}[action]
    if is_htmx(request):
        from fastapi.responses import HTMLResponse

        return toast(HTMLResponse(""), msg)
    return redirect(f"/libraries/{lib.id}", msg)
