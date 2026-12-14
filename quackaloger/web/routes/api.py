"""Small HTMX endpoints used by forms: folder picker, link test, pattern preview."""

from __future__ import annotations

import os
import re
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from sqlmodel import Session, select

from quackaloger.config import get_settings
from quackaloger.core import linker, naming
from quackaloger.core.verticals import get_vertical
from quackaloger.db import get_session
from quackaloger.models import Item, ItemStatus, Source
from quackaloger.web.ui import render

router = APIRouter(prefix="/ui")


def _within_roots(path: Path, roots: list[Path]) -> bool:
    rp = path.resolve()
    return any(rp == r.resolve() or r.resolve() in rp.parents for r in roots)


@router.get("/browse")
def browse(request: Request, path: str = "", target: str = ""):
    roots = get_settings().browse_root_list
    cur = Path(path) if path else None
    if cur is None or not cur.is_dir() or not _within_roots(cur, roots):
        entries = [{"name": str(r), "path": str(r)} for r in roots]
        return render(request, "partials/browse.html", {"cur": None, "parent": None, "entries": entries,
                                                         "target": target, "roots": roots})
    try:
        names = sorted((e for e in os.scandir(cur) if e.is_dir(follow_symlinks=False) and not e.name.startswith(".")),
                       key=lambda e: e.name.lower())
        entries = [{"name": e.name, "path": e.path} for e in names[:500]]
        error = ""
    except OSError as exc:
        entries, error = [], exc.strerror or str(exc)
    parent = cur.parent if _within_roots(cur.parent, roots) and cur.parent != cur else None
    return render(request, "partials/browse.html", {"cur": cur, "parent": parent, "entries": entries,
                                                     "target": target, "error": error, "roots": roots})


@router.post("/preflight")
async def preflight(request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    src_path = (form.get("new_source_path") or "").strip()
    if not src_path and (form.get("source_id") or "").isdigit():
        src = session.get(Source, int(form["source_id"]))
        src_path = src.path if src else ""
    out = (form.get("output_path") or "").strip()
    mode = form.get("link_mode") or "hardlink"
    if not src_path or not out:
        return render(request, "partials/preflight.html", {"result": None})
    return render(request, "partials/preflight.html", {"result": linker.preflight(src_path, out, mode)})


@router.post("/pattern-preview")
async def pattern_preview(request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    vertical = get_vertical(form.get("vertical") or "audiobooks")
    preset = vertical.preset(form.get("preset") or "")
    pattern = (form.get("pattern") or "").strip() or preset.defaults.get("pattern", "")
    error = naming.validate(pattern, preset.tokens)
    file_pattern = (form.get("file_pattern") or "").strip()
    if not error and "file_pattern" in preset.defaults:
        file_pattern = file_pattern or preset.defaults["file_pattern"]
        error = naming.validate(file_pattern, preset.tokens)
    samples: list[dict] = []
    if not error:
        metas = []
        source_id = form.get("source_id") or ""
        if source_id.isdigit():
            items = session.exec(select(Item).where(Item.source_id == int(source_id),
                                                    Item.status.in_([ItemStatus.MATCHED, ItemStatus.CONFIRMED]))
                                 .order_by(Item.confidence.desc()).limit(4)).all()
            metas = [vertical.effective(i) for i in items]
        if len(metas) < 2:
            metas += vertical.sample_metas()
        for meta in metas[:4]:
            try:
                values = vertical.template_values(meta)
                path = naming.render(pattern, values, preset.tokens)
                if file_pattern:
                    path += "/" + naming.render(file_pattern, values, preset.tokens) + ".cbz"
                samples.append({"title": vertical.display(meta)["title"], "path": path})
            except naming.TemplateError as exc:
                error = str(exc)
                break
    samples.sort(key=lambda s: [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s["path"])])
    return render(request, "partials/pattern_preview.html", {"samples": samples, "error": error})


@router.get("/preset-defaults")
def preset_defaults(request: Request, preset: str, vertical: str = "audiobooks"):
    p = get_vertical(vertical).preset(preset)
    return render(request, "partials/preset_info.html", {"preset": p})
