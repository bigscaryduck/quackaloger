from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response
from sqlmodel import Session, func, select

from quackaloger.config import get_settings
from quackaloger.core import jobs, pipeline, projector
from quackaloger.core import prefs as prefs_mod
from quackaloger.core.naming import TemplateError
from quackaloger.core.verticals import get_vertical
from quackaloger.db import get_session
from quackaloger.models import Candidate, EntryState, Item, ItemFile, Library, LibraryEntry, Source
from quackaloger.web import views
from quackaloger.web.ui import redirect, render

router = APIRouter(prefix="/items")


def _item(session: Session, item_id: int) -> Item:
    item = session.get(Item, item_id)
    if not item:
        raise HTTPException(404, "Not found")
    return item


def _back(request: Request, item: Item) -> str:
    return request.query_params.get("back") or f"/items/{item.id}"


def _placements(session: Session, item: Item) -> list[dict]:
    out = []
    for lib in session.exec(select(Library).where(Library.source_id == item.source_id).order_by(Library.name)).all():
        entry = session.exec(select(LibraryEntry).where(LibraryEntry.library_id == lib.id,
                                                         LibraryEntry.item_id == item.id)).first()
        try:
            placement = projector.preview_placement(session, lib, item)
            folder, files, err = placement.folder_rel, placement.files, ""
        except TemplateError as exc:
            folder, files, err = "", [], str(exc)
        out.append({"lib": lib, "entry": entry, "folder": entry.target_rel if entry and entry.target_rel else folder,
                    "files": files, "error": err, "preset": get_vertical(lib.vertical).preset(lib.preset)})
    return out


def _ctx(session: Session, item: Item, **extra) -> dict:
    vertical = get_vertical(item.vertical)
    meta = vertical.effective(item)
    files = views.item_files(session, item)
    cands = session.exec(select(Candidate).where(Candidate.item_id == item.id).order_by(Candidate.score.desc())).all()
    source = session.get(Source, item.source_id)
    fields = vertical.fields()
    return {
        "item": item, "vertical": vertical, "meta": meta, "display": vertical.display(meta), "files": files,
        "media_files": [f for f in files if f.role == "media"], "candidates": cands, "source": source,
        "fields": [(f, vertical.format_field(f.name, meta.get(f.name)), f.name in (item.overrides or {}))
                   for f in fields],
        "placements": _placements(session, item), "issues": views.item_issues(item, meta),
        "summarize": vertical.candidate_summary, "events": views.recent_events(session, 8, item_id=item.id),
        "search_defaults": {"title": meta.get("title", ""), "author": ", ".join((meta.get("authors") or [])[:1])},
        "layout": _layout_ctx(session, item, source, files),
        **extra,
    }


def _layout_ctx(session: Session, item: Item, source: Source | None, files: list[ItemFile]) -> dict:
    """What the "Books in this folder" card can offer: split, merge, or undo a fix."""
    folder = item.source_rel
    is_folder = bool(source and folder and (Path(source.path) / folder).is_dir())
    siblings = session.exec(select(func.count()).select_from(Item).where(
        Item.source_id == item.source_id, Item.source_rel == folder)).one() if is_folder else 1
    media = sum(1 for f in files if f.role == "media")
    return {
        "folder": folder, "is_folder": is_folder, "books": siblings,
        "can_split": is_folder and siblings == 1 and media >= 2,
        "can_merge": is_folder and siblings > 1,
        "manual": (source.layout or {}).get(folder, "") if is_folder and source else "",
    }


@router.get("/{item_id}")
def item_page(request: Request, item_id: int, session: Session = Depends(get_session)):
    item = _item(session, item_id)
    back_lib = request.query_params.get("lib")
    return render(request, "item.html", {**_ctx(session, item), "back_lib": int(back_lib) if back_lib and back_lib.isdigit() else None,
                                         "nav_active": int(back_lib) if back_lib and back_lib.isdigit() else None}, session)


@router.post("/{item_id}/metadata")
async def save_metadata(request: Request, item_id: int, session: Session = Depends(get_session)):
    item = _item(session, item_id)
    vertical = get_vertical(item.vertical)
    form = await request.form()
    values = {f.name: vertical.parse_field(f.name, form.get(f.name, "")) for f in vertical.fields()}
    pipeline.save_overrides(session, item, values)
    session.commit()
    approve = form.get("approve") == "1"
    if approve:
        pipeline.decide(session, item, EntryState.APPROVED)
        msg = f"Saved and added “{item.title}” to every library."
    else:
        pipeline.ensure_entries(session, item)
        session.commit()
        pipeline.resync_item(session, item)
        msg = "Saved. Libraries that already have this book were updated."
    return redirect(_back(request, item), msg)


@router.post("/{item_id}/revert")
def revert(request: Request, item_id: int, session: Session = Depends(get_session)):
    item = _item(session, item_id)
    item.overrides = {}
    item.status = "matched" if item.match_id else "unmatched"
    pipeline.refresh_display(item)
    session.add(item)
    session.commit()
    pipeline.resync_item(session, item)
    return redirect(f"/items/{item.id}", "Your edits were cleared.")


@router.post("/{item_id}/search")
async def search(request: Request, item_id: int, session: Session = Depends(get_session)):
    item = _item(session, item_id)
    vertical = get_vertical(item.vertical)
    form = await request.form()
    query = {k: (form.get(k) or "").strip() for k in ("title", "author", "keywords")}
    prefs = prefs_mod.get_all(session)
    results = vertical.search(query, item, prefs)
    # Store results as candidates so "Use this" works by id.
    pipeline._store_candidates(session, item, results)
    session.commit()
    cands = session.exec(select(Candidate).where(Candidate.item_id == item.id).order_by(Candidate.score.desc())).all()
    return render(request, "partials/candidates.html", {"item": item, "candidates": cands,
                                                         "summarize": vertical.candidate_summary,
                                                         "searched": True, "meta": vertical.effective(item)})


@router.post("/{item_id}/asin")
async def use_id(request: Request, item_id: int, session: Session = Depends(get_session)):
    item = _item(session, item_id)
    vertical = get_vertical(item.vertical)
    form = await request.form()
    ext_id = (form.get("external_id") or "").strip()
    if not ext_id:
        return redirect(f"/items/{item.id}", "Type an ASIN first.", "warn")
    cand = vertical.lookup(ext_id, item, prefs_mod.get_all(session))
    if not cand:
        return redirect(f"/items/{item.id}", f"Couldn't find {ext_id}. Check the ASIN and region in Settings.", "error")
    data = dict(cand.data)
    if cand.cover_url:
        data["cover_url"] = cand.cover_url
    pipeline.apply_match(session, item, cand.provider, cand.external_id, data, cand.score, by_user=True)
    item.overrides = {}
    session.commit()
    pipeline.decide(session, item, EntryState.APPROVED) if form.get("approve") == "1" else pipeline.resync_item(session, item)
    return redirect(_back(request, item), f"Matched to “{item.title}”.")


@router.post("/{item_id}/use/{cand_id}")
async def use_candidate(request: Request, item_id: int, cand_id: int, session: Session = Depends(get_session)):
    item = _item(session, item_id)
    cand = session.get(Candidate, cand_id)
    if not cand or cand.item_id != item.id:
        raise HTTPException(404)
    form = await request.form()
    pipeline.apply_match(session, item, cand.provider, cand.external_id, cand.data, cand.score, by_user=True)
    item.overrides = {}
    session.commit()
    if form.get("approve") == "1":
        pipeline.decide(session, item, EntryState.APPROVED)
        msg = f"Matched and added “{item.title}” to every library."
    else:
        pipeline.ensure_entries(session, item)
        session.commit()
        pipeline.resync_item(session, item)
        msg = f"Matched to “{item.title}”."
    return redirect(_back(request, item), msg)


@router.post("/{item_id}/decide")
async def decide(request: Request, item_id: int, session: Session = Depends(get_session)):
    item = _item(session, item_id)
    form = await request.form()
    state = {"approve": EntryState.APPROVED, "ignore": EntryState.IGNORED, "pending": EntryState.PENDING}.get(
        form.get("action", ""))
    if not state:
        raise HTTPException(400)
    lib_id = form.get("library_id")
    pipeline.decide(session, item, state, [int(lib_id)] if lib_id else None)
    where = session.get(Library, int(lib_id)).name if lib_id else "every library"
    msg = {EntryState.APPROVED: f"Added to {where}.", EntryState.IGNORED: f"Ignored in {where}.",
           EntryState.PENDING: f"Back to review in {where}."}[state]
    return redirect(_back(request, item), msg)


@router.post("/{item_id}/reidentify")
def reidentify(request: Request, item_id: int, session: Session = Depends(get_session)):
    item = _item(session, item_id)
    if item.status == "confirmed":
        item.status = "matched" if item.match_id else "new"
        session.add(item)
        session.commit()
    jobs.submit_identify([item.id], f"Re-identify: {item.title}")
    return redirect(f"/items/{item.id}", "Looking it up again. This page updates when it's done.")


@router.get("/{item_id}/cover")
def cover(item_id: int, session: Session = Depends(get_session)):
    item = session.get(Item, item_id)
    if not item:
        raise HTTPException(404)
    source = session.get(Source, item.source_id)
    cover_file = session.exec(select(ItemFile).where(ItemFile.item_id == item.id, ItemFile.role == "cover")).first()
    headers = {"Cache-Control": "private, max-age=600"}
    if cover_file:
        p = Path(source.path) / cover_file.rel_path
        if p.is_file():
            return FileResponse(p, headers=headers)
    cached = _embedded_cover(session, item, source)
    if cached:
        return FileResponse(cached, headers=headers, media_type=_sniff(cached))
    remote = _remote_cover(item.cover_url) if item.cover_url else None
    if remote:
        return FileResponse(remote, headers=headers, media_type=_sniff(remote))
    return Response(_placeholder_svg(item.title or "?"), media_type="image/svg+xml", headers=headers)


def _embedded_cover(session: Session, item: Item, source: Source) -> Path | None:
    cache_dir = get_settings().config_dir / "covers"
    target = cache_dir / f"{item.id}-{item.fingerprint[:8]}.img"
    if target.exists():
        return target if target.stat().st_size else None
    if not (item.detected or {}).get("has_embedded_cover"):
        return None
    first = session.exec(select(ItemFile).where(ItemFile.item_id == item.id, ItemFile.role == "media")
                         .order_by(ItemFile.position)).first()
    data = b""
    if first:
        try:
            import mutagen

            f = mutagen.File(str(Path(source.path) / first.rel_path))
            tags = getattr(f, "tags", None) or {}
            if hasattr(tags, "getall"):
                pics = tags.getall("APIC")
                data = pics[0].data if pics else b""
            elif "covr" in tags:
                data = bytes(tags["covr"][0])
        except Exception:
            data = b""
    cache_dir.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target if data else None


def _sniff(path: Path) -> str:
    head = path.open("rb").read(12)
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head.lstrip().startswith(b"<"):
        return "image/svg+xml"
    return "image/jpeg"


def _remote_cover(url: str) -> Path | None:
    """Download (or decode) a catalog cover once and serve it from /config/covers.

    Serving it ourselves keeps the UI working offline after the first view and
    avoids redirecting the browser to third party hosts or data: URIs.
    """
    import base64
    import hashlib

    cache_dir = get_settings().config_dir / "covers"
    target = cache_dir / f"remote-{hashlib.sha1(url.encode()).hexdigest()[:16]}.img"
    if target.exists():
        return target if target.stat().st_size else None
    data = b""
    try:
        if url.startswith("data:"):
            head, _, payload = url.partition(",")
            data = base64.b64decode(payload) if head.endswith(";base64") else payload.encode()
        elif url.startswith(("http://", "https://")):
            import httpx

            resp = httpx.get(url, timeout=10, follow_redirects=True)
            if resp.status_code == 200 and resp.headers.get("content-type", "").startswith("image/"):
                data = resp.content
    except Exception:
        data = b""
    if not data:
        return None  # don't cache failures, the network may come back
    cache_dir.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def _placeholder_svg(title: str) -> str:
    import hashlib
    from xml.sax.saxutils import escape

    words = [w for w in title.split() if w[:1].isalnum()]
    initials = escape("".join(w[0] for w in words[:2]).upper() or "?")
    hue = int(hashlib.md5(title.encode()).hexdigest()[:2], 16) * 360 // 256
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
            f'<rect width="100" height="100" fill="hsl({hue},35%,28%)"/>'
            f'<text x="50" y="58" font-family="system-ui,sans-serif" font-size="34" font-weight="600" '
            f'fill="hsl({hue},60%,85%)" text-anchor="middle">{initials}</text></svg>')


MAX_ORIGINAL_FILES = 40


@router.get("/{item_id}/original")
def original(request: Request, item_id: int, session: Session = Depends(get_session)):
    """Modal: the item's source files with their raw tags, and what was parsed from them."""
    item = _item(session, item_id)
    source = session.get(Source, item.source_id)
    vertical = get_vertical(item.vertical)
    root = Path(source.path) if source else Path("/")
    det = item.detected or {}

    detected: list[tuple[str, str]] = []
    for f in vertical.fields():
        value = vertical.format_field(f.name, det.get(f.name))
        if value and f.kind != "textarea":
            detected.append((f.label, value))
    hints = det.get("source_hints") or {}
    hint_text = ", ".join(f"{k}: {vertical.format_field(k, v)}" for k, v in hints.items()
                          if v and k != "raw")
    if hint_text:
        detected.append(("From folder and file names", hint_text))
    if det.get("discs"):
        detected.append(("Disc folders", str(det["discs"])))
    if det.get("incomplete"):
        detected.append(("Download", "Still has partial files"))
    if not detected:
        detected.append(("Nothing", "No tags or useful names were found."))

    all_files = views.item_files(session, item)
    shown = all_files[:MAX_ORIGINAL_FILES]
    files = []
    for f in shown:
        path = root / f.rel_path
        details = None
        if f.role == "media":
            details = vertical.file_details(str(path)) if path.is_file() else {
                "info": {}, "tags": [], "error": "File is no longer there."}
        files.append({"rel": f.rel_path, "role": f.role, "size": f.size, "duration": f.duration_s,
                      "details": details})
    return render(request, "partials/original.html", {
        "item": item, "root": str(root), "detected": detected, "files": files,
        "more": len(all_files) - len(shown),
    })


@router.post("/{item_id}/layout")
async def change_layout(request: Request, item_id: int, session: Session = Depends(get_session)):
    """Split a folder into one book per file, merge it into one book, or undo that."""
    item = _item(session, item_id)
    form = await request.form()
    mode = str(form.get("mode", ""))
    if mode not in ("split", "merge", "auto"):
        raise HTTPException(400, "Unknown layout")
    source = session.get(Source, item.source_id)
    folder = pipeline.set_layout(session, item, "" if mode == "auto" else mode)
    jobs.submit_source_scan(source.id, f"Rescan after {'splitting' if mode == 'split' else 'merging' if mode == 'merge' else 'resetting'} {folder}")
    back = str(form.get("back") or "/")
    msg = {"split": "Splitting into one book per file. The new books show up in To review in a moment.",
           "merge": "Merging into one book. It shows up in To review in a moment.",
           "auto": "Back to automatic detection. The folder is being rescanned."}[mode]
    return redirect(back, msg)
